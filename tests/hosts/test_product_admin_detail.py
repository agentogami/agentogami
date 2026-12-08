"""05.10: retained admin evidence through the authenticated one-host app."""

import httpx
import pytest
from test_admin_projection_rules import _write_sensitive_tool
from test_api import ALICE, OPS, api_client, api_db, no_network, on_the_host, serving
from test_workspace_events import OWNER, OPERATOR, event_app, files_at, headers
from test_workspace_run_attribution import workspace_client
from wiring_harness import settings_for

from brain.ext.vault import DevSealer, Vault
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def preserve_t0510_admin_detail_redaction_registry():
    from agentogami.kernel.events import redact
    saved = list(redact._RUNTIME_VALUES)
    yield
    redact._RUNTIME_VALUES[:] = saved


@pytest.mark.postgres
def test_t0510_admin_detail_moves_real_retained_evidence_without_mutating_it(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("ad")
    root = api_client(tmp_path)
    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api, workspace_client(api, root) as (client, products):
            wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
            store = products.store()
            store.write_file(wid, "design/system-prompt.md", "Support the customer", "brain")
            store.write_file(wid, "resources/private.txt", "private-file-marker", "tools")
            store.record_feedback(wid, rating="down", comment="Needs a better answer")
            vault = Vault(tmp_path / "vault.sqlite", DevSealer("test-admin-detail-master"))
            vault.store_secret(wid, "shop", "admin-detail-secret-only-for-test", kind="api_key")
            products.vault = vault
            before = files_at(products.root)
            response = await client.get(f"/api/admin/workspaces/{wid}/detail", headers=OPS,
                params={"path": "resources/private.txt"})
            assert response.status_code == 200, response.text
            detail = response.json()
            assert detail["workspace_id"] == wid
            purpose = next(row for row in detail["documents"] if row["path"] == "design/system-prompt.md")
            assert purpose == {"path": "design/system-prompt.md", "state": "available", "content": "Support the customer"}
            assert detail["feedback"]["data"]["feedback"][0]["comment"] == "Needs a better answer"
            assert detail["vault"]["data"]["secrets"][0]["name"] == "shop"
            assert detail["usage"]["state"] == "unavailable"
            assert detail["usage"]["data"] is None
            assert "private-file-marker" not in response.text
            assert "admin-detail-secret-only-for-test" not in response.text
            assert "value" not in detail["vault"]["data"]["secrets"][0]
            assert (await client.post(f"/api/admin/workspaces/{wid}/detail", json={},
                headers=OPS)).status_code == 405
            assert files_at(products.root) == before, "admin GET rewrote retained evidence"

    on_the_host(root, scenario())


@pytest.mark.parametrize("caller", ["anonymous", "owner", "client", "tenant", "legacy"])
def test_t0510_admin_detail_requires_operator_and_exact_retained_scope(tmp_path, caller):
    principal = OPERATOR
    if caller in ("client", "tenant"):
        principal = OPERATOR.model_copy(update={caller + "_id": "foreign"})
    app, products = event_app(tmp_path, principals={"operator": principal, "owner": OWNER})
    wid = products.create(OWNER)
    if caller == "legacy":
        wid = products.store().create(OWNER.subject_id)
    before = files_at(products.root)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as client:
            auth = {} if caller == "anonymous" else headers("owner" if caller == "owner" else "operator")
            response = await client.get(f"/api/admin/workspaces/{wid}/detail", headers=auth,
                params={"tenant_id": OWNER.tenant_id, "client_id": OWNER.client_id, "subject_id": OWNER.subject_id})
            absent = await client.get("/api/admin/workspaces/ws_000000000000/detail", headers=auth)
            assert response.status_code == absent.status_code == (401 if caller == "anonymous" else 404)
            assert response.content == absent.content
            assert wid not in response.text

    run_async(scenario())
    assert files_at(products.root) == before


@pytest.mark.postgres
def test_t0510_admin_detail_isolates_corrupt_evidence_without_echoing_it(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("ad")
    root = api_client(tmp_path)
    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api, workspace_client(api, root) as (client, products):
            wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
            store = products.store()
            store.record_feedback(wid, rating="up", comment="Still readable")
            _write_sensitive_tool(store, wid, secret_ref="vault:shop")
            report = store._find(wid) / "tools" / "sensitive_probe" / "v1" / "sandbox-report.json"
            report.write_text('{"secret-marker-unregistered":', encoding="utf-8")
            before = files_at(products.root)
            response = await client.get(f"/api/admin/workspaces/{wid}/detail", headers=OPS)
            assert response.status_code == 200, response.text
            detail = response.json()
            assert detail["tools"] == {"state": "unavailable", "data": None, "reason": "tools evidence is unavailable"}
            assert detail["feedback"]["data"]["feedback"][0]["comment"] == "Still readable"
            assert "secret-marker-unregistered" not in response.text
            assert files_at(products.root) == before

    on_the_host(root, scenario())


@pytest.mark.parametrize("suffix", ["status", "files/design/system-prompt.md", "vault/secrets"])
def test_the_operator_scope_grants_no_tenant_authority_on_ordinary_product_routes(tmp_path, suffix):
    """Moved from the deleted tests/test_admin_read_contract.py::test_static_operator_cannot_read_ordinary_tenant_resources (05.73):
    an operator token reading a tenant's workspace on an ordinary product route gets the same answer as for an id that does not exist.
    The operator reads through the fixed admin routes only."""
    app, products = event_app(tmp_path, principals={"operator": OPERATOR, "owner": OWNER})
    wid = products.create(OWNER)
    before = files_at(products.root)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as client:
            real = await client.get(f"/api/workspaces/{wid}/{suffix}", headers=headers("operator"))
            absent = await client.get(f"/api/workspaces/ws_000000000000/{suffix}", headers=headers("operator"))
            assert real.status_code == absent.status_code
            assert real.content == absent.content and wid not in real.text
            if suffix == "status":
                assert real.status_code == 404
                owner = await client.get(f"/api/workspaces/{wid}/{suffix}", headers=headers("owner"))
                assert owner.status_code == 200, "the owner reads what the operator is refused"

    run_async(scenario())
    assert files_at(products.root) == before
