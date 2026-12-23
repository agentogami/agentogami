"""T04.86: real Postgres custody, write-only human host and trusted resolution."""
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import logging
import asyncio

import httpx
import pytest
from sqlalchemy import select, text
from test_api import ALICE, BOB, CAROL, OPS, api_client, api_db, no_network, on_the_host, token_values
from wiring_harness import edit_yaml, key_secrets, settings_for

from fastapi.routing import iter_route_contexts
from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SecretRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport

pytestmark = pytest.mark.postgres
VALUE = "synthetic-credential-0486-not-a-live-secret"
KEY = "synthetic-sealing-key-0486-not-a-live-key"
KEY_REF = SecretRef(secret="credentials/sealing/v1")


def credential_root(tmp_path, *, staff=False):
    """`staff`: u1 is the client's staff, who may also save a mail account or an SSH host (hosts/credentials.py `check_kind`)."""
    root = api_client(tmp_path)
    def permissions(deploy):
        deploy["credentials"] = {"active_key_id": "v1", "keys": {"v1": {"secret": KEY_REF.secret}}}
        for token in deploy["identity"]["tokens"]:
            if token["user"] == "u1":
                token["scopes"].append("credentials.write")
                if staff:
                    token["client_staff"] = True
    edit_yaml(root / "deploy/dev.yaml", permissions)
    return root


@asynccontextmanager
async def credential_api(schema, tmp_path, root, *, client_id=None, key_values=None):
    model = CensusTransport("anthropic", [])
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY, **(key_values or {})})
    settings = settings_for(schema, tmp_path, root)
    if client_id is not None:
        settings = replace(settings, client_id=client_id)
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
        async with open_kernel(host, load_client(root, "dev"), http_client=http) as kernel:
            app = create_app(kernel, await authenticator_for(kernel))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as client:
                yield client, app, host, model


def test_sealed_credential_never_returned_or_logged(api_db, tmp_path, caplog):
    root = credential_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            caplog.set_level(logging.DEBUG)
            response = await client.put("/api/credentials/shop", headers=ALICE,
                json={"value": VALUE, "kind": "http", "expected_revision": None})
            assert response.status_code == 204, "the authenticated write-only credential route is missing"
            assert response.content == b""
            listing = await client.get("/api/credentials", headers=ALICE)
            assert listing.status_code == 200
            assert VALUE not in listing.text and KEY not in listing.text
            assert listing.json()["credentials"][0]["ref"] == "shop"
            assert (await client.get("/api/credentials/shop", headers=ALICE)).status_code in (404, 405)
            assert (await client.get("/api/credentials", headers=BOB)).status_code == 404
            assert (await client.get("/api/credentials", headers=CAROL)).json()["credentials"] == []
            async with host.engine.connect() as connection:
                payloads = (await connection.execute(text("SELECT payload FROM outbox_events"))).scalars().all()
            assert VALUE not in json.dumps(payloads) and KEY not in json.dumps(payloads)
            assert VALUE not in caplog.text and KEY not in caplog.text
            assert model.requests == []
    on_the_host(root, scenario())


def test_sealed_credential_probe_is_metadata_only_and_unsupported_is_honest(api_db, tmp_path):
    root = credential_root(tmp_path, staff=True)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            for kind in ("http", "ssh"):
                destination = None
                ref = "unbuilt-" + kind
                assert (await client.put("/api/credentials/" + ref, headers=ALICE,
                    json={"value": VALUE, "kind": kind, "expected_revision": None, "destination": destination})).status_code == 204
                response = await client.post("/api/credentials/" + ref + "/test", headers=ALICE)
                assert response.status_code == 200, "the native metadata probe route is missing"
                assert response.json() == {"ok": False, "error": "probe_unsupported"}
                assert VALUE not in response.text
            listing = (await client.get("/api/credentials", headers=ALICE)).json()["credentials"]
            assert all(row["verified_read_only_at"] is None and row["last_test"] == "probe_unsupported" for row in listing)
            assert (await client.post("/api/credentials/unbuilt-http/test", headers=ALICE, json={"dev": True})).status_code == 422
    on_the_host(root, scenario())


def test_sealed_credential_bound_to_tenant_and_ref(api_db, tmp_path):
    from agentogami.adapters.secrets.sealed_pg import SealedSecretResolver
    from agentogami.contracts import SecretUnavailable
    from agentogami.hosts.credential_schema import sealed
    root = credential_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            # Destination metadata cannot be used to persist an unsealed value.
            refused = await client.put("/api/credentials/bad", headers=ALICE,
                json={"value": VALUE, "kind": "postgresql", "expected_revision": None,
                      "destination": {"password": VALUE}})
            assert refused.status_code == 422, "arbitrary credential-bearing destination metadata was accepted"
            assert VALUE not in refused.text
            for name in ("one", "two"):
                assert (await client.put("/api/credentials/" + name, headers=ALICE,
                    json={"value": VALUE, "kind": "http", "expected_revision": None})).status_code == 204
            async with host.engine.connect() as connection:
                rows = (await connection.execute(select(sealed))).mappings().all()
            row = next(dict(row) for row in rows if row["ref"] == "one")
            assert VALUE.encode() not in row["ciphertext"] and KEY.encode() not in row["ciphertext"]
            assert len(row["nonce"]) == 12 and row["ciphertext"] != next(r["ciphertext"] for r in rows if r["ref"] == "two")
            resolver = service._resolver(actor, "one")
            assert (await resolver.resolve(SecretRef(secret="one"))).reveal() == VALUE
            for change in ({"client_id": "foreign"}, {"tenant_id": "foreign"}, {"ref": "two"},
                           {"owner_subject_id": "other"}, {"key_id": "unknown"}, {"revision": row["revision"] + 1}):
                async def swapped(_ref):
                    return {**row, **change}
                broken = SealedSecretResolver(swapped, service._config.keys, host.secrets)
                with pytest.raises(SecretUnavailable) as caught:
                    await broken.resolve(SecretRef(secret="one"))
                assert caught.value.__context__ is None and caught.value.__cause__ is None
                assert VALUE not in repr(caught.value) and KEY not in repr(caught.value)
            for other in (actor.model_copy(update={"tenant_id": "t2"}), actor.model_copy(update={"client_id": "foreign"}),
                          actor.model_copy(update={"subject_id": "u2"})):
                with pytest.raises(SecretUnavailable):
                    await service._resolver(other, "one").resolve(SecretRef(secret="one"))
            with pytest.raises(SecretUnavailable):
                await resolver.resolve(SecretRef(secret="missing"))
    on_the_host(root, scenario())


def test_sealed_credential_key_backend_failure_has_no_plaintext_context(api_db, tmp_path, caplog, monkeypatch):
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            original = host.secrets.resolve
            async def broken(ref):
                if ref == KEY_REF:
                    raise RuntimeError(VALUE + KEY)
                return await original(ref)
            monkeypatch.setattr(host.secrets, "resolve", broken)
            response = await client.put("/api/credentials/backend", headers=ALICE,
                json={"value": VALUE, "kind": "http", "expected_revision": None})
            assert response.status_code == 503, "raw key resolver errors escape the credential boundary"
            assert VALUE not in response.text and KEY not in response.text
            assert VALUE not in caplog.text and KEY not in caplog.text
    on_the_host(root, scenario())


def test_sealed_credential_current_value_rotation_and_key_loss_are_not_cached(api_db, tmp_path):
    from agentogami.contracts import SecretUnavailable
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            async def save(value, revision):
                return await client.put("/api/credentials/rotation", headers=ALICE,
                    json={"value": value, "kind": "http", "expected_revision": revision})
            assert (await save(VALUE, None)).status_code == 204
            resolver = service._resolver(actor, "rotation")
            pinned = service._resolver(actor, "rotation", revision=0)
            assert (await resolver.resolve(SecretRef(secret="rotation"))).reveal() == VALUE
            assert (await save(VALUE + "-rotated", 0)).status_code == 204
            assert (await save("stale", 0)).status_code == 409
            assert (await resolver.resolve(SecretRef(secret="rotation"))).reveal() == VALUE + "-rotated"
            with pytest.raises(SecretUnavailable):
                await pinned.resolve(SecretRef(secret="rotation"))
            env = host.secrets._environ
            env[variable_for(KEY_REF)] = KEY + "wrong"
            for remove in (False, True):
                if remove:
                    env.pop(variable_for(KEY_REF))
                with pytest.raises(SecretUnavailable) as caught:
                    await resolver.resolve(SecretRef(secret="rotation"))
                assert caught.value.__context__ is None and caught.value.__cause__ is None
                assert VALUE not in str(caught.value) and KEY not in str(caught.value)
            env[variable_for(KEY_REF)] = KEY
            assert (await resolver.resolve(SecretRef(secret="rotation"))).reveal() == VALUE + "-rotated"
    on_the_host(root, scenario())


def test_sealed_credential_current_user_owner_and_policy_commit_boundary(api_db, tmp_path, monkeypatch):
    from agentogami.contracts import NotFound, PolicySpec, PrincipalKind
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.revisions import record_revision, lock_name
    from agentogami.kernel.state.advisory import advisory_key
    root = credential_root(tmp_path)
    def grants(deploy):
        for token in deploy["identity"]["tokens"]:
            if token["user"] == "u2":
                token["scopes"].append("credentials.write")
                token["kind"] = "service"
            if token["user"] == "u9":
                token["scopes"].append("credentials.write")
    edit_yaml(root / "deploy/dev.yaml", grants)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            request = {"value": VALUE, "kind": "http", "expected_revision": None}
            assert (await client.put("/api/credentials/nonuser", headers=BOB, json=request)).status_code == 404
            assert (await client.put("/api/credentials/owned", headers=ALICE, json=request)).status_code == 204
            assert (await client.get("/api/credentials", headers=OPS)).json()["credentials"] == []
            assert (await client.put("/api/credentials/owned", headers=OPS,
                json={**request, "expected_revision": 0})).status_code == 404
            for change in ({"kind": PrincipalKind.SERVICE}, {"client_id": "foreign"}, {"scopes": frozenset()}):
                with pytest.raises(NotFound):
                    await service.list(actor.model_copy(update=change))
            entered, release = asyncio.Event(), asyncio.Event()
            original = host.secrets.resolve
            async def gated(ref):
                if ref == KEY_REF:
                    entered.set()
                    await release.wait()
                return await original(ref)
            monkeypatch.setattr(host.secrets, "resolve", gated)
            write = asyncio.create_task(client.put("/api/credentials/locked", headers=ALICE, json=request))
            await asyncio.wait_for(entered.wait(), 3)
            async def revoke():
                async with host.units(scope_of(actor)) as uow:
                    await record_revision(uow, actor.client_id, PolicySpec(roles={"no_credential_role": []}),
                        author="test-policy", effective_at=service._kernel.clock())
            publication = asyncio.create_task(revoke())
            key = advisory_key(lock_name(actor.client_id))
            try:
                async with host.engine.connect() as connection:
                    for _ in range(100):
                        blocked = (await connection.execute(text("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory' AND NOT granted AND classid::bigint=:high AND objid::bigint=:low)"),
                            {"high": (key >> 32) & 0xffffffff, "low": key & 0xffffffff})).scalar_one()
                        if blocked:
                            break
                        await asyncio.sleep(.01)
                    assert blocked, "policy publication must wait for the credential transaction's shared lock"
                assert not publication.done()
            finally:
                release.set()
                response = await write
                await publication
            assert response.status_code == 204
            assert (await client.put("/api/credentials/revoked", headers=ALICE, json=request)).status_code == 404
            assert (await client.get("/api/credentials", headers=ALICE)).status_code == 404
    on_the_host(root, scenario())


def test_sealed_credential_validation_and_check_never_echo_values(api_db, tmp_path):
    from agentogami.hosts.check import check_client, render_json
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            base = {"value": VALUE, "kind": "http", "expected_revision": None}
            for payload in ({**base, "value": " "}, {**base, "value": "\ud800"},
                            {**base, VALUE: VALUE}, {**base, "expected_revision": True},
                            {**base, "owner_subject_id": "u2"}, {**base, "destination": {"dev": True}}):
                response = await client.put("/api/credentials/validation", headers={**ALICE, "Content-Type": "application/json"},
                                            content=json.dumps(payload))
                assert response.status_code == 422
                assert VALUE not in response.text and KEY not in response.text
            assert (await client.put("/api/credentials/validation", json=base)).status_code == 401
    on_the_host(root, scenario())
    shown = render_json(check_client(root, "dev", secrets=key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})))
    assert KEY_REF.secret in shown and VALUE not in shown and KEY not in shown


def test_sealed_credential_invalid_body_leaves_no_exception_context(api_db, tmp_path):
    from starlette.requests import Request
    from starlette.exceptions import HTTPException
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            route = next(route for route in iter_route_contexts(app.routes) if route.path == "/api/credentials/{ref}" and "PUT" in route.methods)
            parser = next(dep.call for dep in route.dependant.dependencies if dep.name == "payload")
            async def receive():
                return {"type": "http.request", "body": json.dumps({"value": VALUE, "kind": VALUE}).encode(), "more_body": False}
            request = Request({"type": "http", "headers": [(b"content-type", b"application/json")]}, receive)
            actor = (await app.state.credentials._authority.current(host.settings.client_id, "t1", "u1")).principal
            with pytest.raises(HTTPException) as caught:
                await parser(request, actor)
            assert caught.value.__context__ is None, "validation input remains attached to the credential refusal"
            assert caught.value.__cause__ is None
    on_the_host(root, scenario())


def test_sealed_credential_key_ids_rotate_without_global_resolver_installation(api_db, tmp_path):
    from agentogami.contracts import SecretUnavailable
    root = credential_root(tmp_path)
    key2 = SecretRef(secret="credentials/sealing/v2")
    def config(deploy):
        deploy["credentials"]["keys"]["v2"] = {"secret": key2.secret}
    edit_yaml(root / "deploy/dev.yaml", config)
    async def scenario():
        async with credential_api(api_db, tmp_path, root, key_values={variable_for(key2): KEY + "v2"}) as (client, app, host, model):
            client_id = host.settings.client_id
            assert (await client.put("/api/credentials/keyrotation", headers=ALICE,
                json={"value": VALUE, "kind": "http", "expected_revision": None})).status_code == 204
            with pytest.raises(SecretUnavailable):
                await host.secrets.resolve(SecretRef(secret="keyrotation"))
        edit_yaml(root / "deploy/dev.yaml", lambda deploy: deploy["credentials"].update(active_key_id="v2"))
        async with credential_api(api_db, tmp_path, root, client_id=client_id,
            key_values={variable_for(key2): KEY + "v2"}) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(client_id, "t1", "u1")).principal
            assert (await service._resolver(actor, "keyrotation").resolve(SecretRef(secret="keyrotation"))).reveal() == VALUE
            assert (await client.put("/api/credentials/keyrotation", headers=ALICE,
                json={"value": VALUE + "new", "kind": "http", "expected_revision": 0})).status_code == 204
            [metadata] = (await client.get("/api/credentials", headers=ALICE)).json()["credentials"]
            assert metadata["key_id"] == "v2" and metadata["revision"] == 1
            assert (await service._resolver(actor, "keyrotation").resolve(SecretRef(secret="keyrotation"))).reveal() == VALUE + "new"
    on_the_host(root, scenario())


def test_sealed_credential_deployment_is_disabled_without_key_configuration(api_db, tmp_path):
    root = api_client(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            assert app.state.credentials._config is None
            assert (await client.get("/api/credentials", headers=ALICE)).status_code == 404
            assert (await client.put("/api/credentials/off", headers=ALICE,
                json={"value": VALUE, "kind": "http", "expected_revision": None})).status_code == 404
            assert model.requests == []
    on_the_host(root, scenario())


def test_sealed_credential_write_rechecks_current_authority_after_key_await(api_db, tmp_path, monkeypatch):
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service, authority = app.state.credentials, app.state.credentials._authority
            original = host.secrets.resolve
            class RevokedAuthority:
                async def current(self, *args):
                    return None
            async def revoke_at_key(ref):
                result = await original(ref)
                if ref == KEY_REF:
                    service._authority = RevokedAuthority()
                return result
            monkeypatch.setattr(host.secrets, "resolve", revoke_at_key)
            response = await client.put("/api/credentials/recheck", headers=ALICE,
                json={"value": VALUE, "kind": "http", "expected_revision": None})
            assert response.status_code == 404
            service._authority = authority
            assert (await client.get("/api/credentials", headers=ALICE)).json()["credentials"] == []
    on_the_host(root, scenario())
