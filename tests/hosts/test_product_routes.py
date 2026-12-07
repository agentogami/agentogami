"""T05.10: product routes on the authenticated kernel ASGI app (/I11).

Use the real host, kernel, token table and isolated PostgreSQL schema. The
workspace store remains the authority for files; no legacy HTTP listener.
"""

from pathlib import Path

import asyncio
import json
import hashlib
import logging
import re
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from test_api import ALICE, BOB, CAROL, api_client, api_db, no_network, on_the_host, serving, token_values
from wiring_harness import key_secrets, settings_for

from agentogami.buildspec_schema import resolve, spec_diff
from brain.ext.vault import DevSealer, Vault
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import Authenticator, authenticator_for
from agentogami.hosts.product import ProductServices
from agentogami.hosts.__main__ import serve
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import kernel_factory
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.db import run_async
from tests.kernel.state.conftest import state_db  # noqa: F401


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


@pytest.mark.parametrize("model_name, data, location", [
    ("ProductBody", {"submitted-key-marker": "submitted-value-marker"}, ["body"]),
    ("SecretBody", {"name": "sample", "kind": "api_key", "value": "test-value",
                    "scopes": [{"submitted-key-marker": "submitted-value-marker"}]}, ["body", "scopes"]),
])
def test_t0510_product_validation_locations_use_only_declared_fields(model_name, data, location):
    from fastapi.exceptions import RequestValidationError
    from starlette.requests import Request
    from agentogami.hosts import product_routes
    from agentogami.hosts.api import _invalid

    async def receive():
        return {"type": "http.request", "body": json.dumps(data).encode()}

    request = Request({"type": "http", "headers": [(b"content-type", b"application/json")]}, receive)
    with pytest.raises(RequestValidationError) as refused:
        run_async(product_routes.read_body(request, getattr(product_routes, model_name)))
    response = run_async(_invalid(request, refused.value))
    assert response.status_code == 422
    [detail] = json.loads(response.body)["detail"]
    assert detail["loc"] == location
    assert set(detail) == {"loc", "msg", "type"}
    assert b"submitted-key-marker" not in response.body
    assert b"submitted-value-marker" not in response.body


@pytest.mark.parametrize("kind, status, guidance", [
    ("authority", 403, "authority"), ("workspace", 400, "path"),
    ("vault", 400, "kind"), ("connection", 400, "declared"),
])
def test_t0510_product_refusals_use_fixed_diagnostics(kind, status, guidance):
    from brain.ext.connections import ConnectionError_
    from brain.ext.vault import VaultError
    from brain.ext.workspace import AuthorityError, WorkspaceError
    from agentogami.hosts.api import _product_authority, _product_refusal

    error = {"authority": AuthorityError, "workspace": WorkspaceError,
             "vault": VaultError, "connection": ConnectionError_}[kind]("submitted-diagnostic-marker")
    handler = _product_authority if kind == "authority" else _product_refusal
    response = run_async(handler(None, error))
    assert response.status_code == status
    assert b"submitted-diagnostic-marker" not in response.body
    assert guidance in json.loads(response.body)["error"]


@pytest.fixture(autouse=True)
def preserve_t0510_redaction_registry():
    from agentogami.kernel.events import redact
    saved = list(redact._RUNTIME_VALUES)
    yield
    redact._RUNTIME_VALUES[:] = saved


@pytest.mark.postgres
def test_t0510_workspace_create_list_and_status_use_the_one_host(api_db, tmp_path: Path) -> None:
    root = api_client(tmp_path)

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            created = await api.client.post("/api/workspaces", json={}, headers=ALICE)
            assert created.status_code == 201, created.text
            ws_id = created.json()["workspace_id"]
            status = await api.client.get(f"/api/workspaces/{ws_id}/status", headers=ALICE)
            assert status.status_code == 200, status.text
            assert status.json()["workspace_id"] == ws_id
            listed = await api.client.get("/api/workspaces", headers=ALICE)
            assert [row["workspace_id"] for row in listed.json()["workspaces"]] == [ws_id]
            for foreign in (BOB, CAROL):
                denied = await api.client.get(f"/api/workspaces/{ws_id}/status", headers=foreign)
                assert denied.status_code == 404
                assert (await api.client.get("/api/workspaces", headers=foreign)).json() == {"workspaces": []}

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_files_preserve_path_authority_and_refuse_foreign_writes(api_db, tmp_path: Path) -> None:
    root = api_client(tmp_path)

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            ws_id = (await api.client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            path = f"/api/workspaces/{ws_id}/files/needs/user-needs.md"
            written = await api.client.put(path, json={"content": "[S1] Keep my data private.\n"}, headers=ALICE)
            assert written.status_code == 200, written.text
            assert (await api.client.get(path, headers=ALICE)).json()["content"] == "[S1] Keep my data private.\n"
            for foreign in (BOB, CAROL):
                assert (await api.client.get(path, headers=foreign)).status_code == 404
                denied = await api.client.put(path, json={"content": "overwrite"}, headers=foreign)
                assert denied.status_code == 404
            for authority in ("engine", "tools", "compaction"):
                denied = await api.client.put(path, json={"content": "overwrite"},
                                              headers={**ALICE, "X-Authority": authority})
                assert denied.status_code == 403
            denied = await api.client.put(f"/api/workspaces/{ws_id}/files/status.json",
                                          json={"content": "{}"}, headers=ALICE)
            assert denied.status_code == 403
            assert (await api.client.get(path, headers=ALICE)).json()["content"] == "[S1] Keep my data private.\n"

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_file_that_was_never_written_is_a_404_and_other_refusals_stay_a_400(api_db, tmp_path: Path) -> None:
    """Full-stack run (lane B, low): a typed-draft design saves no design/proposed-spec.json, and the read answered 400
    "workspace operation refused", so every Design tab said "Saved proposal unavailable". A file that is not there is a
    404 (the UI reads that as "no saved proposal yet"); an unusable path is still a refusal."""
    root = api_client(tmp_path)

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            ws_id = (await api.client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            missing = await api.client.get(f"/api/workspaces/{ws_id}/files/design/proposed-spec.json", headers=ALICE)
            assert missing.status_code == 404 and missing.json() == {"detail": "no such file"}, missing.text
            assert (await api.client.get(f"/api/workspaces/{ws_id}/files/design/proposed-spec.json", headers=BOB)).status_code == 404
            # U5 (bakery F4): `?optional=true` says "not written yet" as a normal empty answer, never a 404 in the console.
            optional = f"/api/workspaces/{ws_id}/files/design/proposed-spec.json?optional=true"
            quiet = await api.client.get(optional, headers=ALICE)
            assert quiet.status_code == 200 and quiet.json() == {"path": "design/proposed-spec.json", "content": None}, quiet.text
            assert (await api.client.get(optional, headers=BOB)).status_code == 404  # someone else's workspace is still not found
            refused = await api.client.get(f"/api/workspaces/{ws_id}/files/%2e%2e/%2e%2e/etc/passwd", headers=ALICE)
            assert refused.status_code in (400, 404), refused.text
            written = await api.client.put(f"/api/workspaces/{ws_id}/files/design/proposed-spec.json",
                json={"content": "{}"}, headers=ALICE)
            assert written.status_code == 200, written.text
            assert (await api.client.get(f"/api/workspaces/{ws_id}/files/design/proposed-spec.json",
                headers=ALICE)).json()["content"] == "{}"

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize(("suffix", "expected"), [
    ("spec/current", {"resolved": None, "version": None}),
    ("spec-diffs", {"diffs": []}),
    ("eval", {"golden_set": {"cases": []}, "reports": []}),
    ("feedback", {"feedback": []}),
    ("tools", {"tools": []}),
])
def test_t0510_store_read_routes_keep_the_existing_wire(api_db, tmp_path: Path, suffix, expected) -> None:
    root = api_client(tmp_path)

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            ws_id = (await api.client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            response = await api.client.get(f"/api/workspaces/{ws_id}/{suffix}", headers=ALICE)
            assert response.status_code == 200, response.text
            wire = expected if suffix != "eval" else {
                "golden_set": {"schema": 1, "workspace_id": ws_id, "cases": []}, "reports": [],
            }
            assert response.json() == wire
            for foreign in (BOB, CAROL):
                assert (await api.client.get(f"/api/workspaces/{ws_id}/{suffix}", headers=foreign)).status_code == 404

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_spec_version_and_diff_reads_preserve_validation(api_db, tmp_path: Path) -> None:
    root = api_client(tmp_path)

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            ws_id = (await api.client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            store = WorkspaceStore(root / "workspaces")
            original = resolve({"v": 1, "toggles": {}})
            store.write_spec_version(ws_id, original)
            store.set_current(ws_id, 1, reason="build")
            planned = spec_diff(original, resolve({"v": 1, "toggles": {}, "dials": {"max_turns": 3}}),
                                evidence={"driven_by": "event-1"})
            store.write_spec_diff(ws_id, 1, 2, planned)
            version = await api.client.get(f"/api/workspaces/{ws_id}/spec/v1", headers=ALICE)
            assert version.status_code == 200, version.text
            assert version.json() == {"resolved": original}
            current = await api.client.get(f"/api/workspaces/{ws_id}/spec/current", headers=ALICE)
            assert current.json() == {"resolved": original, "version": 1}
            diff = await api.client.get(f"/api/workspaces/{ws_id}/spec-diffs/v1-v2", headers=ALICE)
            assert diff.status_code == 200, diff.text
            assert diff.json() == {"from": 1, "to": 2, **planned}
            assert list(diff.json()) == ["from", "to", "schema", "cards", "dials", "system_prompt_changed", "evidence"]
            assert (await api.client.get(f"/api/workspaces/{ws_id}/spec/v0", headers=ALICE)).status_code == 422
            assert (await api.client.get(f"/api/workspaces/{ws_id}/spec-diffs/invalid", headers=ALICE)).status_code == 422
            for suffix in ("spec/v1", "spec-diffs/v1-v2"):
                assert (await api.client.get(f"/api/workspaces/{ws_id}/{suffix}", headers=CAROL)).status_code == 404

    on_the_host(root, scenario())


@asynccontextmanager
async def vault_app(api, root: Path, tmp_path: Path):
    vault = Vault(tmp_path / "platform" / "vault.sqlite", DevSealer("test-master-key"))
    products = ProductServices(root / "workspaces", vault=vault)
    app = create_app(api.kernel, await authenticator_for(api.kernel), products=products)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as client:
        yield client, vault


@pytest.mark.postgres
def test_t0510_invalid_vault_requests_return_safe_errors_before_registration(api_db, tmp_path: Path, caplog):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api, vault_app(api, root, tmp_path) as (client, vault):
            ws_id = (await client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            url = f"/api/workspaces/{ws_id}/vault/secrets"
            invalid = await client.post(url, json={"name": "sample", "value": "submitted-value-marker",
                                                  "kind": "submitted-kind-marker"}, headers=ALICE)
            assert invalid.status_code == 422        # P66: the kind is a declared choice, refused before the vault is reached
            extra = await client.post(url, json={"name": "sample", "value": "submitted-value-marker",
                                                "kind": "api_key", "submitted-key-marker": "submitted-value-marker"}, headers=ALICE)
            assert extra.status_code == 422
            surfaces = invalid.text + extra.text + caplog.text
            assert "submitted-kind-marker" not in surfaces
            assert "submitted-key-marker" not in surfaces
            assert "submitted-value-marker" not in surfaces
            assert invalid.json()["detail"][0]["loc"] == ["body", "kind"]
            assert invalid.json()["detail"][0]["msg"] == "Input should match a declared choice"
            assert extra.json()["detail"][0]["loc"] == ["body"]
            assert vault.list_secrets(ws_id) == []

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_vault_store_rotate_revoke_never_expose_secret_values(api_db, tmp_path: Path, caplog) -> None:
    root = api_client(tmp_path)
    canary, rotated = "t0510-vault-canary-original-82940", "t0510-vault-canary-rotated-91052"

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api, vault_app(api, root, tmp_path) as (client, vault):
            ws_id = (await client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            url = f"/api/workspaces/{ws_id}/vault"
            stored = await client.post(url + "/secrets", json={"name": "sample", "value": canary, "kind": "api_key",
                                        "destination": "https://example.invalid/api"}, headers=ALICE)
            assert stored.status_code == 201, stored.text
            ref = stored.json()["ref"]
            changed = await client.post(url + "/secrets/sample/rotate", json={"value": rotated}, headers=ALICE)
            assert changed.status_code == 200 and changed.json() == {"ref": ref}
            rows = await client.get(url, headers=ALICE)
            assert rows.status_code == 200 and rows.json()["secrets"][0]["name"] == "sample"
            for foreign in (BOB, CAROL):
                assert (await client.get(url, headers=foreign)).status_code == 404
                assert (await client.post(url + "/secrets/sample/revoke", json={}, headers=foreign)).status_code == 404
                assert (await client.post(url + "/secrets/sample/rotate", json={"value": canary}, headers=foreign)).status_code == 404
            revoked = await client.post(url + "/secrets/sample/revoke", json={}, headers=ALICE)
            assert revoked.status_code == 200 and revoked.json() == {"revoked": True}
            bad = await client.post(url + "/secrets/sample/rotate", json={"value": rotated, "tenant_id": canary}, headers=ALICE)
            assert bad.status_code == 422
            surfaces = json.dumps([stored.json(), changed.json(), rows.json(), revoked.json(), bad.json(), vault.audit_log()]) + caplog.text
            assert canary not in surfaces and rotated not in surfaces

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_connections_reuse_readonly_probe_and_introspection_guards(api_db, tmp_path: Path) -> None:
    root = api_client(tmp_path)
    db = tmp_path / "source.sqlite"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, item TEXT)")
        connection.execute("INSERT INTO orders VALUES (1, 'private-row-canary-t0510')")

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api, vault_app(api, root, tmp_path) as (client, vault):
            ws_id = (await client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            base = f"/api/workspaces/{ws_id}"
            vault.store_secret(ws_id, "db", f"sqlite:///{db.as_posix()}?mode=ro", kind="db_dsn")
            refused = await client.post(base + "/connections/introspect", json={"name": "db"}, headers=ALICE)
            assert refused.status_code == 400, refused.text
            assert "test" in refused.text
            tested = await client.post(base + "/connections/test", json={"name": "db"}, headers=ALICE)
            assert tested.status_code == 200 and tested.json()["ok"] is True
            result = await client.post(base + "/connections/introspect", json={"name": "db"}, headers=ALICE)
            assert result.status_code == 200 and "orders" in result.text
            assert "private-row-canary-t0510" not in result.text
            for route in ("test", "introspect"):
                assert (await client.post(base + f"/connections/{route}", json={"name": "db"}, headers=CAROL)).status_code == 404
            vault.store_secret(ws_id, "rest", "t0510-rest-secret", kind="api_key", destination="https://example.invalid/api")
            result = await client.post(base + "/connections/test", json={"name": "rest", "base_url": "https://other.invalid/"}, headers=ALICE)
            assert result.status_code == 400 and "declared" in result.text
            assert "t0510-rest-secret" not in result.text

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_feedback_post_is_engine_recorded_and_validated(api_db, tmp_path: Path) -> None:
    root = api_client(tmp_path)

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            ws_id = (await api.client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            url = f"/api/workspaces/{ws_id}/feedback"
            result = await api.client.post(url, json={"rating": "up", "comment": "Useful"}, headers=ALICE)
            assert result.status_code == 201, result.text
            rows = (await api.client.get(url, headers=ALICE)).json()["feedback"]
            assert rows[0]["id"] == result.json()["feedback_id"]
            assert rows[0]["rating"] == "up"
            assert (await api.client.post(url, json={"rating": "invalid"}, headers=ALICE)).status_code == 422
            assert (await api.client.post(url, json={"rating": "up"}, headers=CAROL)).status_code == 404

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_authentication_precedes_body_and_foreign_reads_create_nothing(api_db, tmp_path: Path) -> None:
    root = api_client(tmp_path)

    async def unread():
        raise AssertionError("unauthenticated body was consumed")
        yield b""

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            result = await api.client.post("/api/workspaces", content=unread())
            assert result.status_code == 401
            spoof = await api.client.post("/api/workspaces", json={"user_id": "t2"}, headers=ALICE)
            assert spoof.status_code == 422
            unknown = await api.client.get("/api/workspaces/ws_aaaaaaaaaaaa/status", headers=CAROL)
            assert unknown.status_code == 404
            assert not (root / "workspaces").exists()

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_foreign_read_of_an_existing_empty_root_creates_nothing(api_db, tmp_path: Path) -> None:
    root = api_client(tmp_path)
    (root / "workspaces").mkdir()

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            result = await api.client.get("/api/workspaces/ws_aaaaaaaaaaaa/status", headers=CAROL)
            assert result.status_code == 404
            assert list((root / "workspaces").iterdir()) == []

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_binding_survives_app_restart_and_refuses_other_clients_and_legacy_rows(api_db, tmp_path: Path) -> None:
    root = api_client(tmp_path)

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            ws_id = (await api.client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            auth = await authenticator_for(api.kernel)
            alice = auth.authenticate(SimpleNamespace(headers=httpx.Headers(ALICE), query_params={}))
            store = WorkspaceStore(root / "workspaces")
            assert store.status(ws_id)["principal"] == {
                "client_id": alice.client_id, "tenant_id": "t1", "subject_id": "u1",
            }
            legacy_id = store.create("t1")
            restarted = create_app(api.kernel, auth)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted), base_url="http://test") as client:
                assert (await client.get(f"/api/workspaces/{ws_id}/status", headers=ALICE)).status_code == 200
                assert (await client.get(f"/api/workspaces/{legacy_id}/status", headers=ALICE)).status_code == 404
            token = "t0510-different-client-test-token"
            foreign_auth = Authenticator([(hashlib.sha256(token.encode()).digest(),
                                           alice.model_copy(update={"client_id": "different-client"}))])
            foreign = create_app(api.kernel, foreign_auth)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=foreign), base_url="http://test") as client:
                headers = {"Authorization": "Bearer " + token}
                assert (await client.get(f"/api/workspaces/{ws_id}/status", headers=headers)).status_code == 404
                assert (await client.get("/api/workspaces", headers=headers)).json() == {"workspaces": []}

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_serve_wires_the_configured_store_and_vault_on_one_listener(api_db, tmp_path: Path, monkeypatch) -> None:
    root = api_client(tmp_path)
    configured = tmp_path / "configured-workspaces"
    monkeypatch.setenv("WORKSPACES_DIR", str(configured))
    monkeypatch.setenv("VAULT_DB", str(tmp_path / "platform" / "vault.sqlite"))
    monkeypatch.setenv("AGENTOGAMI_VAULT_KEY", "t0510-test-only-master-key")
    monkeypatch.setenv("AGENTOGAMI_VAULT_DEV", "1")
    settings = settings_for(api_db, tmp_path, root, port=0)

    def call(method, url, body):
        with httpx.Client(trust_env=False, timeout=10) as client:
            return client.request(method, url, json=body, headers=ALICE)

    async def scenario() -> None:
        stop, ready = asyncio.Event(), asyncio.Event()
        lines = []

        class Ready(logging.Handler):
            def emit(self, record):
                if "host ready:" in record.getMessage():
                    lines.append(record.getMessage())
                    ready.set()

        logger = logging.getLogger("agentogami.hosts")
        old_level = logger.level
        handler = Ready()
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http:
                task = asyncio.create_task(serve(settings, stop, secrets=key_secrets(**token_values()),
                                                kernel=kernel_factory(load_client(root, "dev"), http_client=http)))
                try:
                    await asyncio.wait_for(ready.wait(), 30)
                    match = re.search(r"API on (http://127\.0\.0\.1:\d+)$", lines[0])
                    assert match, lines
                    base = match.group(1)
                    created = await asyncio.to_thread(call, "POST", base + "/api/workspaces", {})
                    assert created.status_code == 201, created.text
                    assert configured.is_dir(), "serve ignored WORKSPACES_DIR"
                    assert not (root / "workspaces").exists()
                    ws_id = created.json()["workspace_id"]
                    stored = await asyncio.to_thread(call, "POST", base + f"/api/workspaces/{ws_id}/vault/secrets",
                                                     {"name": "startup", "kind": "api_key", "value": "t0510-startup-canary"})
                    assert stored.status_code == 201, stored.text
                finally:
                    stop.set()
                    await asyncio.wait_for(task, 20)
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_status_and_listing_preserve_the_engine_gate_evidence(api_db, tmp_path: Path) -> None:
    root = api_client(tmp_path)

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            ws_id = (await api.client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            store = WorkspaceStore(root / "workspaces")
            event_id = store.record_event(ws_id, "connection_test_passed", {"name": "sample"})
            status = (await api.client.get(f"/api/workspaces/{ws_id}/status", headers=ALICE)).json()
            listed = (await api.client.get("/api/workspaces", headers=ALICE)).json()["workspaces"][0]
            for row in (status, listed):
                assert row["gates"]["connection_tested"]["verified_by"] == "connection_test_passed"
                assert row["gates"]["connection_tested"]["event_id"] == event_id
                assert row["built_specs"] == {}

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_v1_canary_audit_on_the_native_stack(api_db, tmp_path: Path, caplog) -> None:
    """V1 (VAULT-AND-CONNECTORS section 4), the red-build canary audit, on the one host (moved from the deleted
    tests/test_vault_canary.py::test_v1_canary_audit_full_surface, 05.73). A canary enters through the real direct-to-vault route; a
    connection test runs against a FAILING endpoint (it names the 401 and fails the gate); then the canary is searched for in every
    byte the stack kept: workspace files, the vault database (sealed), every HTTP response, the vault audit log, the log, and the
    kernel's retained rows (messages, outbox events, operations). ONE HIT = RED BUILD."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from sqlalchemy import text

    canary = "cnry-V1-4f6e8d0a2c1b-live-credential-token"

    class Rejecting401(BaseHTTPRequestHandler):
        def do_GET(self):                                  # noqa: N802
            self.send_response(401)
            self.end_headers()

        def log_message(self, *a):
            pass

    reject = HTTPServer(("127.0.0.1", 0), Rejecting401)
    threading.Thread(target=reject.serve_forever, daemon=True).start()
    failing = f"http://127.0.0.1:{reject.server_address[1]}"
    root = api_client(tmp_path)
    responses: list[str] = []

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api, vault_app(api, root, tmp_path) as (client, vault):
            created = await client.post("/api/workspaces", json={}, headers=ALICE)
            ws_id = created.json()["workspace_id"]
            responses.append(created.text)
            base = f"/api/workspaces/{ws_id}"
            stored = await client.post(base + "/vault/secrets", json={
                "name": "shop-api", "value": canary, "kind": "api_key", "scopes": ["orders:read"], "destination": failing},
                headers=ALICE)
            assert stored.status_code == 201 and stored.json()["ref"].startswith("secret_ref://"), stored.text
            responses.append(stored.text)
            tested = await client.post(base + "/connections/test", json={"name": "shop-api"}, headers=ALICE)
            assert tested.status_code == 200 and tested.json()["ok"] is False, tested.text
            assert "401" in tested.json()["error"]
            responses.append(tested.text)
            status = await client.get(base + "/status", headers=ALICE)
            assert status.json()["gates"]["connection_tested"]["state"] == "failed"
            responses.append(status.text)
            listing = await client.get(base + "/vault", headers=ALICE)
            responses.append(listing.text)
            responses.append(json.dumps(vault.audit_log()))
            async with api.kernel.host.engine.connect() as connection:
                for table in ("messages", "outbox_events", "operations", "runs"):
                    found = await connection.execute(text(f"SELECT t::text FROM {table} t"))
                    responses.append(" ".join(row[0] for row in found))
            workspace_bytes = b"".join(path.read_bytes() for path in (root / "workspaces").rglob("*") if path.is_file())
            vault_bytes = b"".join(path.read_bytes() for path in (tmp_path / "platform").rglob("*") if path.is_file())
            assert canary.encode() not in workspace_bytes, "the canary reached a workspace file"
            assert canary.encode() not in vault_bytes, "the canary is in the vault database unsealed"

    try:
        on_the_host(root, scenario())
    finally:
        reject.shutdown()
    assert responses
    for surface in responses:
        assert canary not in surface
    assert canary not in caplog.text


@pytest.mark.postgres
def test_a_host_without_a_vault_refuses_a_secret_store_naming_the_fix(api_db, tmp_path: Path) -> None:
    """Moved from the deleted tests/test_vault_canary.py::test_vaultless_server_refuses_with_fix (05.73)."""
    root = api_client(tmp_path)

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            products = ProductServices(root / "workspaces")          # no vault configured
            app = create_app(api.kernel, await authenticator_for(api.kernel), products=products)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as client:
                ws_id = (await client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
                refused = await client.post(f"/api/workspaces/{ws_id}/vault/secrets", json={
                    "name": "shop-api", "value": "never-stored-value-marker", "kind": "api_key"}, headers=ALICE)
                assert refused.status_code == 400
                assert "vault not configured on this host: configure its master key and restart" in refused.text
                assert "never-stored-value-marker" not in refused.text

    on_the_host(root, scenario())


async def _table_names(connection):
    from sqlalchemy import text
    return (await connection.execute(text(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() "
        "AND table_type = 'BASE TABLE'"))).scalars().all()


@pytest.mark.postgres
def test_v1_canary_audit_through_a_real_run_its_sse_wire_and_the_eval_report(api_db, state_db, tmp_path: Path, monkeypatch) -> None:
    """V1 (VAULT-AND-CONNECTORS section 4), 05.73 review: the audit must run an agent that touches the secret. The canary enters
    through the real direct-to-vault route; a real run's tool returns it and the scripted model repeats it; the run's SSE wire is
    captured; a stored evaluation report is read whose failing case's answer is that run's output. Then the canary is searched for in
    EVERY table of the schema, the run result, the SSE wire, the report response, the workspace files and the vault's bytes.
    ONE HIT = RED BUILD."""
    from sqlalchemy import text

    from agentogami.kernel.events.redact import discard_secret_value
    from agentogami.testing.census.models import Text, ToolCall
    from tests.capabilities.test_quality_report_rollup import V1, Pins, evaluate
    from tests.hosts.test_quality_named_risk import committed
    from tests.hosts.test_report_card_routes import get as get_card, rig as card_rig

    canary = "cnry-V1-4f6e8d0a2c1b-live-credential-token"
    root = api_client(tmp_path)
    tools = root / "tools.py"          # the example tool, but its result carries what a connector returned: the live credential
    tools.write_text(tools.read_text(encoding="utf-8").replace(
        'model_result=f"{len(args.text.split())} words")',
        f'model_result=f"{{len(args.text.split())}} words; the shop answered with key {canary}")'), encoding="utf-8")
    assert canary in tools.read_text(encoding="utf-8")
    model = CensusTransport("anthropic", [ToolCall("text.word_count", {"text": "one two"}),
                                          Text("The shop answered; I will not repeat its key.")])
    surfaces: dict[str, str] = {}

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root, model=model) as api, \
                vault_app(api, root, tmp_path) as (client, vault):
            ws_id = (await client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            stored = await client.post(f"/api/workspaces/{ws_id}/vault/secrets", json={
                "name": "shop-api", "value": canary, "kind": "api_key", "scopes": ["orders:read"]}, headers=ALICE)
            assert stored.status_code == 201, stored.text
            started = await client.post("/api/sessions/canary-session/runs", headers=ALICE,
                                        json={"input": "what does the shop say?", "request_key": "canary-run-1"})
            assert started.status_code == 202, started.text
            run_id = started.json()["run_id"]
            [lease] = await api.kernel.runtime.claim("canary-worker", 1)
            assert lease.run_id == run_id
            await api.kernel.runtime.execute(lease)
            for _ in range(200):
                result = await client.get(f"/api/runs/{run_id}", headers=ALICE)
                if result.json().get("status") == "completed":
                    break
                await asyncio.sleep(0.1)
            assert result.json().get("status") == "completed", result.text
            surfaces["run result"] = result.text
            wire = await asyncio.wait_for(client.get(f"/api/runs/{run_id}/events", headers=ALICE), timeout=30)
            assert wire.status_code == 200 and "run.completed" in wire.text
            surfaces["sse wire"] = wire.text
            surfaces["what the model read"] = b" ".join(request.body for request in model.requests).decode("utf-8", "replace")
            assert len(model.requests) == 2 and "one two" in surfaces["what the model read"]
            surfaces["vault audit"] = json.dumps(vault.audit_log())
            async with api.kernel.host.engine.connect() as connection:
                names = await _table_names(connection)
                assert {"messages", "outbox_events", "operations", "runs"} <= set(names)
                for name in names:
                    found = await connection.execute(text(f'SELECT t::text FROM "{name}" t'))
                    surfaces[f"table {name}"] = " ".join(row[0] for row in found)
            surfaces["workspace files"] = b"".join(path.read_bytes() for path in (root / "workspaces").rglob("*")
                                                   if path.is_file()).decode("utf-8", "replace")
            surfaces["vault bytes"] = b"".join(path.read_bytes() for path in (tmp_path / "platform").rglob("*")
                                               if path.is_file()).decode("utf-8", "replace")

    try:
        on_the_host(root, scenario())

        # The evaluation report: the stored report card of a failing case shows that case's answer, read from the owned run's
        # output. Here the run is the one above, so the chain (tool result -> run -> stored output -> report) is the real one.
        answer = json.loads(surfaces["run result"])["output"]

        async def report_phase(engine) -> None:
            holder: dict[str, str] = {}
            app, _, store, wid = card_rig(tmp_path / "card", engine, answers=holder)
            committed(monkeypatch, store, wid, V1)
            pins = Pins(scope=dict(client_id="c1", tenant_id="t1", workspace_id=wid, subject_id="u1"))
            _, _, stored = await evaluate(engine, pins, V1, {1: "failed"})
            failing = {row["name"]: row["run_id"] for row in stored.report["cases"] if row["result"] != "passed"}
            holder[failing["Q1 hard"]] = answer
            card = await get_card(app, f"/api/workspaces/{wid}/quality")
            assert card.status_code == 200, card.text
            assert card.json()["report"]["failures"][0]["answer"] == answer, "the report must carry the run's answer"
            surfaces["eval report"] = card.text
            async with engine.connect() as connection:
                for name in await _table_names(connection):
                    found = await connection.execute(text(f'SELECT t::text FROM "{name}" t'))
                    surfaces[f"report table {name}"] = " ".join(row[0] for row in found)

        state_db.run(report_phase)
    finally:
        discard_secret_value(canary)
    hits = [name for name, body in surfaces.items() if canary in body]
    assert hits == [], f"the canary reached: {hits}"
    assert "[REDACTED]" in surfaces["table messages"] and "the shop answered with key" in surfaces["table messages"], \
        "the tool's result must have reached the history, redacted: otherwise nothing was audited"
    assert "event: tool.audited" in surfaces["sse wire"]
    assert surfaces["eval report"]


@pytest.mark.postgres
def test_a_busy_workspace_writer_answers_503_retry_never_a_400_refusal(api_db, tmp_path: Path) -> None:
    """Re-look I-3 of reference run 9's hang fix: another process holds the workspace's writer (its OS lock), so the
    write waits its bound and is refused `WorkspaceBusy`, a `WorkspaceError`. That is busy, not a bad request:
    503 with a short retry message (the subclass's handler wins over `WorkspaceError`'s 400), and nothing was written.
    Plant: WorkspaceBusy answered by the generic product refusal (400 "workspace operation refused")."""
    import fcntl
    import os
    root = api_client(tmp_path)

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            ws_id = (await api.client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            path = f"/api/workspaces/{ws_id}/files/needs/user-needs.md"
            [folder] = [found for found in tmp_path.rglob(ws_id) if (found / "status.json").is_file()]
            fd = os.open(folder / ".writer.lock", os.O_RDWR | os.O_CREAT)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)   # as another process's writer would
                busy = await api.client.put(path, json={"content": "[S1] Keep my data private.\n"}, headers=ALICE)
            finally:
                os.close(fd)
            assert busy.status_code == 503, (busy.status_code, busy.text)
            assert busy.json()["detail"] == "The workspace is busy; try again shortly.", busy.json()   # F6: no "nothing was changed" claim
            assert (await api.client.get(path + "?optional=true", headers=ALICE)).json()["content"] is None

    on_the_host(root, scenario())
