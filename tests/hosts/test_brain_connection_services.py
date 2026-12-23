"""04.88: native tools and ASGI metadata route use actual sealed custody."""
from contextlib import asynccontextmanager
import asyncio
from dataclasses import asdict
import importlib
import importlib.util
import json

import httpx
import pytest
from sqlalchemy import event, select, text

from test_api import ALICE, BOB, CAROL, api_db, no_network, on_the_host, token_values
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from test_credential_introspection import sql_database as connection_database

from agentogami.adapters.secrets import variable_for
from agentogami.adapters.sql import PostgresDriver
from agentogami.contracts import NotFound
from brain.build_destination import BrainBuildDestination
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.credential_introspection import CredentialIntrospection
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.dispatch.tool_context import _ClientDepsBinding
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.state import tables
from agentogami.testing.census import CensusTransport, Text, ToolCall

pytestmark = pytest.mark.postgres


def connection_root(tmp_path):
    root = credential_root(tmp_path, staff=True)
    def configure(raw):
        raw["profile"] = "act"
        raw["tools"] = {"modules": ["brain.connection_tools"]}
    edit_yaml(root / "agent.yaml", configure)
    return root


@asynccontextmanager
async def composed(schema, tmp_path, root, script=(), *, fixed_destination=False):
    from agentogami.hosts.brain_connections import connection_client_deps
    holder = {}
    products = ProductServices(tmp_path / "connections-workspaces")
    def source(identity):
        if fixed_destination:
            return holder["destination"]
        return BrainBuildDestination(products.owned(identity.principal, holder["wid"]), None,
            tenant_id=identity.principal.tenant_id, workspace_id=holder["wid"], principal=identity.principal, budget_ceiling=1.0)
    deps = connection_client_deps(_ClientDepsBinding(source), lambda: holder["service"],
        introspection=lambda: holder["metadata"])
    model = CensusTransport("anthropic", script)
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings_for(schema, tmp_path, root), secrets=secrets) as host:
        async with open_kernel(host, load_client(root, "dev"), http_client=http, client_deps=deps) as kernel:
            authority = await authenticator_for(kernel)
            app = create_app(kernel, authority, products=products)
            service = app.state.credentials
            service._probe_driver = PostgresDriver(dev=True)
            metadata = app.state.credential_introspection
            metadata._driver = PostgresDriver(dev=True)
            holder.update(service=service, metadata=metadata)
            actor = (await authority.current(host.settings.client_id, "t1", "u1")).principal
            holder["wid"] = products.create(actor)
            if fixed_destination:
                holder["destination"] = BrainBuildDestination(products.owned(actor, holder["wid"]), None,
                    tenant_id=actor.tenant_id, workspace_id=holder["wid"], principal=actor, budget_ceiling=1.0)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as client:
                yield client, app, kernel, actor, holder["wid"], model, holder["metadata"]


def credential(case):
    return {"value": case.credential.reveal(), "kind": "postgresql", "expected_revision": None,
        "destination": asdict(case.binding.destination)}


@pytest.mark.parametrize("name", ["test_connection", "introspect_database"])
def test_connection_native_read_uses_card_principal_and_returns_untrusted_fixed_output(api_db, connection_database, tmp_path, caplog, name):
    sql_database = connection_database
    root = connection_root(tmp_path)
    async def scenario():
        async with composed(api_db, tmp_path, root, (ToolCall(name, {"ref": "orders"}), Text("Read complete"))) as (client, app, kernel, actor, wid, model, metadata):
            assert (await client.put("/api/credentials/orders", headers=ALICE, json=credential(sql_database))).status_code == 204
            attribution = WorkspaceAttribution(workspace_id=wid, client_id=actor.client_id, tenant_id=actor.tenant_id,
                subject_id=actor.subject_id, kind="user")
            run_id = await kernel.runtime._start_authenticated(actor, f"brain:{wid}", "Inspect the connection", name, _workspace=attribution)
            [lease] = await kernel.runtime.claim("connection-host", 1)
            await kernel.runtime.execute(lease)
            async with kernel.host.engine.connect() as conn:
                operations = list((await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run_id))).mappings())
                events = (await conn.execute(select(tables.outbox_events.c.payload))).scalars().all()
            # READ actions have durable read audits rather than write operations.
            assert operations == []
            request = json.loads(model.requests[-1].body)
            returns = [block for message in request["messages"] for block in message.get("content", [])
                if isinstance(block, dict) and block.get("type") == "tool_result"]
            returned = json.loads(returns[-1]["content"][0]["text"])
            assert returned["untrusted"] is True, returned
            output = json.dumps(returned)
            if name == "introspect_database":
                assert 'row_count' in output and 'orders' in output and '1000.50' not in output
                listed = (await client.get("/api/credentials", headers=ALICE)).json()["credentials"]
                assert listed[0]["verified_read_only_at"] is None, "introspection must not write verification truth"
            else:
                assert '"ok": true' in output
                listed = (await client.get("/api/credentials", headers=ALICE)).json()["credentials"]
                assert listed[0]["verified_read_only_at"] is not None
            assert sql_database.credential.reveal() not in output + json.dumps(events) + caplog.text
            assert KEY not in output + json.dumps(events) + caplog.text
    on_the_host(root, scenario())


def test_connection_owned_metadata_projects_exact_nonsecret_destination_and_revision(api_db, tmp_path, caplog):
    import base64
    import struct
    root = connection_root(tmp_path)
    encoded = base64.b64encode(struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + b"x" * 32).decode()
    destination = {"host": "db.example.com", "port": 5432, "database": "orders", "schema": "public", "driver": "postgresql",
        "ssh": {"credential": "bastion", "credential_version": "3", "bastion_host": "bastion.example.com",
            "bastion_port": 22, "host_key": "ssh-ed25519 " + encoded, "target_ip": "10.1.2.3"}}
    async def scenario():
        async with composed(api_db, tmp_path, root) as (client, app, kernel, actor, wid, model, metadata):
            for revision, schema in ((None, "public"), (0, "reporting")):
                requested = {**destination, "schema": schema}
                assert (await client.put("/api/credentials/orders", headers=ALICE, json={"value": "synthetic-binding-value-0488",
                    "kind": "postgresql", "expected_revision": revision, "destination": requested})).status_code == 204
                response = await client.get("/api/credentials", headers=ALICE)
                [row] = response.json()["credentials"]
                assert row.get("destination") == requested, "card metadata lacks exact safe destination binding"
                assert row["revision"] == (0 if revision is None else 1)
                assert set(row) == {"ref", "kind", "revision", "key_id", "verified_read_only_at", "last_test", "last_tested_at", "destination",
                                "entered_by", "entered_at", "dedicated", "dedicated_mark"}
                assert row["verified_read_only_at"] is None
                assert "synthetic-binding-value-0488" not in response.text + caplog.text and KEY not in response.text + caplog.text
            assert (await client.get("/api/credentials", headers=BOB)).status_code == 404
            assert (await client.get("/api/credentials", headers=CAROL)).json()["credentials"] == []
            assert model.requests == []
    on_the_host(root, scenario())


@pytest.mark.parametrize("action", ["test", "metadata"])
def test_connection_card_stale_revision_refuses_before_key_or_native_io(api_db, connection_database, tmp_path, monkeypatch, action):
    root = connection_root(tmp_path)
    async def scenario():
        async with composed(api_db, tmp_path, root) as (client, app, kernel, actor, wid, model, metadata):
            assert (await client.put("/api/credentials/orders", headers=ALICE, json=credential(connection_database))).status_code == 204
            [observed] = (await client.get("/api/credentials", headers=ALICE)).json()["credentials"]
            replacement = {**credential(connection_database), "expected_revision": observed["revision"]}
            assert (await client.put("/api/credentials/orders", headers=ALICE, json=replacement)).status_code == 204
            lookups, native = [], []
            resolve = kernel.host.secrets.resolve
            async def record_key(ref):
                if ref == KEY_REF:
                    lookups.append(True)
                return await resolve(ref)
            class NoNative:
                async def read(self, *args, **kwargs):
                    native.append("metadata")
                    raise AssertionError("stale card reached native metadata")
                async def probe(self, *args, **kwargs):
                    native.append("test")
                    raise AssertionError("stale card reached native probe")
            monkeypatch.setattr(kernel.host.secrets, "resolve", record_key)
            app.state.credentials._probe_driver = metadata._driver = NoNative()
            response = await client.post(f"/api/credentials/orders/{action}?expected_revision={observed['revision']}", headers=ALICE)
            assert response.status_code == 404, "stale card revision was accepted"
            assert lookups == [] and native == []
            [current] = (await client.get("/api/credentials", headers=ALICE)).json()["credentials"]
            assert current["revision"] == 1 and current["verified_read_only_at"] is None and current["last_test"] is None
    on_the_host(root, scenario())


@pytest.mark.parametrize("action", ["test", "metadata"])
def test_connection_card_revision_rotation_during_key_wait_has_zero_native_io(api_db, connection_database, tmp_path, monkeypatch, action):
    root = connection_root(tmp_path)
    async def scenario():
        async with composed(api_db, tmp_path, root) as (client, app, kernel, actor, wid, model, metadata):
            assert (await client.put("/api/credentials/orders", headers=ALICE, json=credential(connection_database))).status_code == 204
            entered, release = asyncio.Event(), asyncio.Event()
            resolve, pause, native = kernel.host.secrets.resolve, True, []
            async def gated(ref):
                nonlocal pause
                result = await resolve(ref)
                if ref == KEY_REF and pause:
                    pause = False
                    entered.set()
                    await release.wait()
                return result
            class NoNative:
                async def read(self, *args, **kwargs):
                    native.append("metadata")
                    raise AssertionError("rotated card reached native metadata")
                async def probe(self, *args, **kwargs):
                    native.append("test")
                    raise AssertionError("rotated card reached native probe")
            monkeypatch.setattr(kernel.host.secrets, "resolve", gated)
            app.state.credentials._probe_driver = metadata._driver = NoNative()
            pending = asyncio.create_task(client.post(f"/api/credentials/orders/{action}?expected_revision=0", headers=ALICE))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                replacement = {**credential(connection_database), "expected_revision": 0}
                assert (await client.put("/api/credentials/orders", headers=ALICE, json=replacement)).status_code == 204
            finally:
                release.set()
                response = await asyncio.wait_for(pending, 3)
            assert response.status_code == 200 and response.json()["ok"] is False
            assert native == []
            [current] = (await client.get("/api/credentials", headers=ALICE)).json()["credentials"]
            assert current["revision"] == 1 and current["verified_read_only_at"] is None
    on_the_host(root, scenario())


def test_connection_metadata_route_fixed_bodyless_owner_scope_and_ref_boundary(api_db, connection_database, tmp_path):
    sql_database = connection_database
    assert importlib.util.find_spec("agentogami.hosts.credential_action_routes") is not None, "fixed credential metadata route is missing"
    root = connection_root(tmp_path)
    async def scenario():
        async with composed(api_db, tmp_path, root) as (client, app, kernel, actor, wid, model, metadata):
            assert (await client.put("/api/credentials/orders", headers=ALICE, json=credential(sql_database))).status_code == 204
            response = await client.post("/api/credentials/orders/metadata", headers=ALICE)
            assert response.status_code == 200 and response.json()["ok"]
            assert response.json()["untrusted"] is True
            tables = response.json()["metadata"]["schemas"][0]["tables"]
            assert next(t for t in tables if t["name"] == "orders")["row_count"] == 4
            for forbidden in (BOB, CAROL):
                assert (await client.post("/api/credentials/orders/metadata", headers=forbidden)).status_code == 404
            assert (await client.post("/api/credentials/absent/metadata", headers=ALICE)).status_code == 404
            for data in ({"sql": "SELECT * FROM orders"}, {"actor": "other"}, {"ref": "other"}, {"value": "synthetic-body-secret"}):
                refused = await client.post("/api/credentials/orders/metadata", headers=ALICE, json=data)
                assert refused.status_code == 422 and "synthetic-body-secret" not in refused.text
            assert model.requests == []
    on_the_host(root, scenario())


@pytest.mark.parametrize("name", ["test_connection", "introspect_database"])
@pytest.mark.parametrize("change", ["owner", "deleted"])
def test_connection_read_rechecks_fixed_workspace_before_credential_io(api_db, tmp_path, name, change):
    root = connection_root(tmp_path)
    async def scenario():
        async with composed(api_db, tmp_path, root, (ToolCall(name, {"ref": "orders"}), Text("Refused")),
                fixed_destination=True) as (client, app, kernel, actor, wid, model, metadata):
            # Accepted fixed Alice destination exists before either change.
            store = ProductServices(tmp_path / "connections-workspaces").store()
            status = store.status(wid)
            if change == "owner":
                store._write_status(wid, {**status, "principal": {**status["principal"], "subject_id": "other"}})
            else:
                (store._find(wid) / "status.json").unlink()
            credential_io = []
            def observe(conn, cursor, statement, parameters, context, executemany):
                if "cap_credentials" in statement:
                    credential_io.append(statement)
            event.listen(kernel.host.engine.sync_engine, "before_cursor_execute", observe)
            try:
                attribution = WorkspaceAttribution(workspace_id=wid, client_id=actor.client_id,
                    tenant_id=actor.tenant_id, subject_id=actor.subject_id, kind="user")
                # The routed selector would 404 the changed workspace before the lower
                # credential-I/O guard under test, so use base admission (b28c934b) and
                # register the lifecycle root as the routed host does (eb9146f5).
                from agentogami.kernel.policy import scope_of
                from agentogami.kernel.runtime.workspace_lifecycle import register_workspace
                async with kernel.runtime.default._units(scope_of(actor)) as uow:
                    await register_workspace(uow, attribution)
                await kernel.runtime.default._start_authenticated(actor, f"brain:{wid}", "Inspect", name, _workspace=attribution)
                [lease] = await kernel.runtime.claim("stale-connection-workspace", 1)
                await kernel.runtime.execute(lease)
                assert credential_io == [], "stale workspace reached credential/probe/metadata I/O"
            finally:
                event.remove(kernel.host.engine.sync_engine, "before_cursor_execute", observe)
            request = json.loads(model.requests[-1].body)
            returns = [block for message in request["messages"] for block in message.get("content", [])
                if isinstance(block, dict) and block.get("type") == "tool_result"]
            assert returns, request
            returned = json.loads(returns[-1]["content"][0]["text"])
            assert "error" in returned and "ok" not in returned, returned
    on_the_host(root, scenario())


@pytest.mark.parametrize("name", ["test_connection", "introspect_database"])
def test_a_failed_connection_tells_the_brain_and_the_card_which_stage_failed(api_db, connection_database, tmp_path, caplog, name):
    """A card whose port has no server answers the stable stage code and its one plain sentence, to the
    brain's tool result and to the card's own test route; neither carries the login, the password or the key."""
    import socket
    from agentogami.adapters.sql import connection_failure
    sql_database = connection_database
    root = connection_root(tmp_path)
    with socket.socket() as spare:
        spare.bind(("127.0.0.1", 0))
        closed = spare.getsockname()[1]
    entered = credential(sql_database)
    entered["destination"] = {**entered["destination"], "host": "127.0.0.1", "port": closed}
    sentence = connection_failure("database_connection_refused")

    async def scenario():
        async with composed(api_db, tmp_path, root, (ToolCall(name, {"ref": "orders"}), Text("Read complete"))) as (client, app, kernel, actor, wid, model, metadata):
            assert (await client.put("/api/credentials/orders", headers=ALICE, json=entered)).status_code == 204
            attribution = WorkspaceAttribution(workspace_id=wid, client_id=actor.client_id, tenant_id=actor.tenant_id,
                subject_id=actor.subject_id, kind="user")
            await kernel.runtime._start_authenticated(actor, f"brain:{wid}", "Inspect the connection", name, _workspace=attribution)
            [lease] = await kernel.runtime.claim("connection-host", 1)
            await kernel.runtime.execute(lease)
            request = json.loads(model.requests[-1].body)
            returns = [block for message in request["messages"] for block in message.get("content", [])
                if isinstance(block, dict) and block.get("type") == "tool_result"]
            returned = json.loads(returns[-1]["content"][0]["text"])
            assert (returned["ok"], returned["error"], returned["message"]) == (False, "database_connection_refused", sentence)
            card = (await client.post("/api/credentials/orders/test", headers=ALICE)).json()
            assert card == {"ok": False, "error": "database_connection_refused", "message": sentence}
            told = json.dumps(returned) + json.dumps(card) + caplog.text
            assert sql_database.credential.reveal() not in told and sql_database.role not in json.dumps(returned) + json.dumps(card)
            assert KEY not in told
    on_the_host(root, scenario())
