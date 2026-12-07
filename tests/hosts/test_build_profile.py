"""05.18 host authority and candidate-only profile selection."""
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from agentogami.contracts import AgentSpec, Principal, PrincipalKind, Profile
from agentogami.buildspec_schema import load_archetype
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.api import _invalid
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.buildspec_validation import buildspec_validation_router
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.requirements import act_requirements
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.testing.db import run_async
from test_api import ALICE, api_client, api_db, fetch, no_network, on_the_host, serving, TABLE, with_tokens
from wiring_harness import edit_yaml, settings_for

pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


ROOT = Path(__file__).resolve().parents[2]
TOKEN = "profile-test-token-0123456789abcdef"
HEADERS = {"Authorization": "Bearer " + TOKEN}


def fixture(tmp_path, *, kind=PrincipalKind.USER, scopes=("workspace.build",),
            current_scopes=None, ceiling=Profile.ACT, eligible=True):
    principal = Principal(client_id="assist-minimal", tenant_id="tenant", subject_id="owner",
                          kind=kind, scopes=frozenset(scopes))
    current = principal.model_copy(update={"scopes": frozenset(scopes if current_scopes is None else current_scopes)})
    auth = Authenticator([(hashlib.sha256(TOKEN.encode()).digest(), principal)],
                         identities=[CurrentIdentity(current, frozenset())])
    client = load_client(ROOT / "examples/assist_minimal", "dev")
    raw = client.spec.model_dump(mode="json")
    raw["profile"] = ceiling.value
    # A real deployment approval rule must also appear in the dry run.
    raw["policy"]["approvals"] = {"workspace.build": {"reviewers": {"role": "owner"}}}
    client = replace(client, spec=AgentSpec.model_validate(raw))
    kernel = SimpleNamespace(client=client, act_requirements=act_requirements() if eligible else None)
    # The trusted report now uses the same actual source-verifying Composer as
    # the build. This route fixture has no register/assemble/database operation.
    from agentogami.adapters.secrets import EnvSecretResolver
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.kernel.compose import Composer
    kernel.composer = Composer(client_id=principal.client_id, deploy=client.deploy,
        units=None, budget=None, secrets=EnvSecretResolver({}), ceiling=None,
        catalog=CATALOG, client_root=client.root, act_requirements=kernel.act_requirements)
    store = WorkspaceStore(tmp_path)
    products = ProductServices(tmp_path, workspaces=store)
    wid = products.create(principal)
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, _invalid)
    app.include_router(buildspec_validation_router(kernel, products, auth))
    return app, store, products, principal, wid


def test_t0518_profile_api_explicit_choice_persists_and_stale_revision_refuses(tmp_path, monkeypatch):
    now = ["2026-10-15T11:46:48Z"]
    monkeypatch.setattr("brain.ext.workspace._now", lambda: now[0])
    app, store, _, _, wid = fixture(tmp_path)
    original = store.status(wid)
    assert original["updated_at"] == "2026-10-15T11:46:48Z"

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/workspaces/{wid}/composition/profile"
            initial = await client.get(path, headers=HEADERS)
            assert initial.status_code == 200, initial.text
            assert initial.json()["profile"] == "assist" and initial.json()["revision"] == 0
            now[0] = "2026-10-15T11:46:49Z"
            chosen = await client.put(path, headers=HEADERS, json={"expected_revision": 0, "profile": "act"})
            assert chosen.status_code == 200, chosen.text
            assert chosen.json()["revision"] == 1 and chosen.json()["profile"] == "act"
            assert (await client.get(path, headers=HEADERS)).json() == chosen.json()
            stale = await client.put(path, headers=HEADERS, json={"expected_revision": 0, "profile": "assist"})
            assert stale.status_code == 409
    run_async(scenario())
    updated = store.status(wid)
    assert updated["updated_at"] == "2026-10-15T11:46:49Z"
    assert {key: value for key, value in updated.items() if key not in {"build_profile", "updated_at"}} == {
        key: value for key, value in original.items() if key != "updated_at"}


@pytest.mark.parametrize("options,status", [
    ({"kind": PrincipalKind.SERVICE}, 403), ({"kind": PrincipalKind.TRIGGER}, 403),
    ({"scopes": ()}, 403), ({"current_scopes": ()}, 403),
    ({"ceiling": Profile.ASSIST}, 403), ({"eligible": False}, 403),
])
def test_t0518_profile_api_requires_current_human_authority_and_host_eligibility(tmp_path, options, status):
    app, store, _, _, wid = fixture(tmp_path, **options)
    original = store.status(wid)
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.put(f"/api/workspaces/{wid}/composition/profile", headers=HEADERS,
                                        json={"expected_revision": 0, "profile": "act"})
            assert response.status_code == status, response.text
    run_async(scenario())
    assert store.status(wid) == original


def test_t0518_report_uses_exact_person_choice_and_preserves_unrelated_deployment_approvals(tmp_path):
    app, store, _, _, wid = fixture(tmp_path)
    store.write_file(wid, "design/proposed-spec.json", json.dumps(load_archetype("browser")), "brain")
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/workspaces/{wid}/composition"
            before = await client.get(path, headers=HEADERS)
            assert before.status_code == 200, before.text
            # D5: this design's tools are all reads, so the deployment's approvals (about its own tools) do not refuse ASSIST
            assert before.json()["report"]["ok"] is True and before.json()["report"]["validation"]["profile"] == "assist"
            assert before.json()["build_profile"] == (await client.get(path + "/profile", headers=HEADERS)).json()
            chosen = await client.put(path + "/profile", headers=HEADERS, json={"profile": "act", "expected_revision": 0})
            assert chosen.status_code == 200
            after = await client.get(path, headers=HEADERS)
            assert after.status_code == 200, after.text
            data = after.json()
            assert data["build_profile"] == chosen.json()
            assert data["report"]["validation"]["profile"] == "act" and data["report"]["ok"] is True
            assert data["registered"] is False and data["spec_ref"] is None
    run_async(scenario())


@pytest.mark.parametrize("body", [
    {"profile": "operator", "expected_revision": 0}, {"profile": "act", "expected_revision": True},
    {"profile": "act", "expected_revision": 0, "actor": {"subject_id": "forged"}},
    {"profile": "act", "expected_revision": 0, "policy": {"approvals": {}}},
])
def test_t0518_profile_route_refuses_malicious_metadata_without_echo_or_write(tmp_path, body):
    app, store, _, _, wid = fixture(tmp_path)
    before = store.status(wid)
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.put(f"/api/workspaces/{wid}/composition/profile", headers=HEADERS, json=body)
            assert response.status_code == 422
            assert "forged" not in response.text and '"input"' not in response.text
    run_async(scenario())
    assert store.status(wid) == before


@pytest.mark.parametrize("field,value", [("client_id", "other-client"), ("tenant_id", "other-tenant"), ("subject_id", "other-person")])
def test_t0518_profile_read_and_write_refuse_foreign_binding(tmp_path, field, value):
    app, store, products, principal, wid = fixture(tmp_path)
    foreign = principal.model_copy(update={field: value})
    foreign_wid = products.create(foreign)
    before = store.status(foreign_wid)
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/workspaces/{foreign_wid}/composition/profile"
            assert (await client.get(path, headers=HEADERS)).status_code == 404
            assert (await client.put(path, headers=HEADERS, json={"profile": "act", "expected_revision": 0})).status_code == 404
    run_async(scenario())
    assert store.status(foreign_wid) == before


@pytest.mark.postgres
def test_t0518_real_host_profile_choice_leaves_live_spec_policy_runs_and_grants_untouched(api_db, tmp_path, monkeypatch):
    now = ["2026-10-15T11:46:48Z"]
    monkeypatch.setattr("brain.ext.workspace._now", lambda: now[0])
    root = api_client(tmp_path)
    with_tokens(root, {**TABLE[0], "scopes": ["text.read", "workspace.build"]}, *TABLE[1:])
    edit_yaml(root / "agent.yaml", lambda raw: raw.update(profile="act"))

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid = (await api.client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            products = ProductServices(root / "workspaces")
            store = products.store()
            store.set_client_agent(wid, "existing-live-agent")
            status = store.status(wid)
            assert status["updated_at"] == "2026-10-15T11:46:48Z"
            tables = ("policy_revisions", "session_grants", "spec_snapshots", "runs")
            before = {name: await fetch(api.host, f"SELECT * FROM {name}") for name in tables}
            now[0] = "2026-10-15T11:46:49Z"
            response = await api.client.put(f"/api/workspaces/{wid}/composition/profile", headers=ALICE,
                                           json={"profile": "act", "expected_revision": 0})
            assert response.status_code == 200, response.text
            after = {name: await fetch(api.host, f"SELECT * FROM {name}") for name in tables}
            assert after == before
            updated = store.status(wid)
            assert updated["updated_at"] == "2026-10-15T11:46:49Z"
            assert {key: value for key, value in updated.items() if key not in {"build_profile", "updated_at"}} == {
                key: value for key, value in status.items() if key != "updated_at"}
    on_the_host(root, scenario())
