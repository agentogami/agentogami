"""04.88a current credential-card authority, with real sealed custody and PG."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
import importlib
import json
from pathlib import Path
import sys

import pytest
from sqlalchemy import text

from test_api import ALICE, api_db, on_the_host
from test_sealed_credentials import KEY, KEY_REF, credential_api, credential_root

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapters"))
from test_sql_connector import sql_database as _shared_sql_database
from test_credential_probe_races import revoke
from agentogami.adapters.sql import PostgresDriver
from agentogami.contracts import NotFound
from agentogami.testing.db import isolated_schema

pytestmark = pytest.mark.postgres


@pytest.fixture
def sql_database(pg_schema):
    # Other tests migrate the session schema. Grant the client role only its
    # own tables, and finish the role's teardown before dropping this schema.
    with isolated_schema(pg_schema.url) as schema:
        yield from _shared_sql_database.__wrapped__(schema)


def host_introspector(service, driver=None):
    try:
        cls = importlib.import_module("agentogami.hosts.credential_introspection").CredentialIntrospection
    except ModuleNotFoundError:
        pytest.fail("current-authority fixed metadata host service is missing", pytrace=False)
    return cls(service, driver=driver or PostgresDriver(dev=True))


def body(case, revision=None):
    return {"value": case.credential.reveal(), "kind": "postgresql", "expected_revision": revision,
        "destination": asdict(case.binding.destination)}


def test_credential_introspection_uses_current_card_authority_without_task(api_db, sql_database, tmp_path, caplog):
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            assert (await client.put("/api/credentials/meta", headers=ALICE, json=body(sql_database))).status_code == 204
            tool = host_introspector(service)
            result = await tool.introspect(actor, "meta")
            assert result.ok, result.error
            tables = {t["name"]: t for t in result.metadata["schemas"][0]["tables"]}
            assert tables["orders"]["row_count"] == 4
            for changes in ({"client_id": "other"}, {"tenant_id": "other"}, {"subject_id": "u3"}):
                with pytest.raises(NotFound):
                    await tool.introspect(actor.model_copy(update=changes), "meta")
            with pytest.raises(NotFound):
                await tool.introspect(actor, "another-ref")
            assert model.requests == []
            serialized = json.dumps(result.metadata)
            assert sql_database.credential.reveal() not in serialized + caplog.text
            assert KEY not in serialized + caplog.text
            async with host.engine.connect() as connection:
                payloads = (await connection.execute(text("SELECT payload FROM outbox_events"))).scalars().all()
            assert sql_database.credential.reveal() not in json.dumps(payloads)
    on_the_host(root, scenario())


@pytest.mark.parametrize("change", ["rotation", "policy"])
def test_credential_introspection_rechecks_after_key_lookup_before_io(api_db, sql_database, tmp_path, monkeypatch, change):
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            assert (await client.put("/api/credentials/key-meta", headers=ALICE, json=body(sql_database))).status_code == 204
            entered, release = asyncio.Event(), asyncio.Event()
            original, pause = host.secrets.resolve, True
            async def gated(ref):
                nonlocal pause
                key = await original(ref)
                if ref == KEY_REF and pause:
                    pause = False
                    entered.set()
                    await release.wait()
                return key
            monkeypatch.setattr(host.secrets, "resolve", gated)
            calls = []
            class NeverRead:
                async def read(self, *args, **kwargs):
                    calls.append(True)
                    raise AssertionError("revoked metadata attempted native I/O")
            pending = asyncio.create_task(host_introspector(service, NeverRead()).introspect(actor, "key-meta"))
            await asyncio.wait_for(entered.wait(), 3)
            try:
                if change == "policy":
                    await revoke(service, host, actor)
                else:
                    assert (await client.put("/api/credentials/key-meta", headers=ALICE,
                        json=body(sql_database, 0))).status_code == 204
            finally:
                release.set()
            result = await pending
            assert not result.ok and result.metadata is None
            assert calls == [] and model.requests == []
    on_the_host(root, scenario())


@pytest.mark.parametrize("stop", ["deadline", "cancel"])
def test_credential_introspection_keeps_custody_until_native_cleanup(api_db, sql_database, tmp_path, monkeypatch, stop):
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            assert (await client.put("/api/credentials/drain-meta", headers=ALICE, json=body(sql_database))).status_code == 204
            entered, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
            real = PostgresDriver(dev=True)
            class DrainDriver:
                async def read(self, *args, **kwargs):
                    await real.read(*args, **kwargs)
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        draining.set()
                        await release.wait()
            tool = host_introspector(service, DrainDriver())
            module = importlib.import_module("agentogami.hosts.credential_introspection")
            monkeypatch.setattr(module, "_TIMEOUT_MS", 800 if stop == "deadline" else 30_000)
            pending = asyncio.create_task(tool.introspect(actor, "drain-meta"))
            mutation = None
            try:
                await asyncio.wait_for(entered.wait(), 3)
                mutation = asyncio.create_task(client.put("/api/credentials/drain-meta", headers=ALICE,
                    json=body(sql_database, 0)))
                if stop == "cancel":
                    pending.cancel()
                await asyncio.wait_for(draining.wait(), 3)
                await asyncio.wait({pending, mutation}, timeout=.05)
                assert not pending.done() and not mutation.done(), "plaintext custody escaped undrained native work"
                pending.cancel()
                await asyncio.wait({pending, mutation}, timeout=.05)
                assert not pending.done() and not mutation.done(), "repeated cancellation released custody"
            finally:
                release.set()
                if not entered.is_set():
                    pending.cancel()
                try:
                    await asyncio.wait_for(pending, 3)
                except asyncio.CancelledError:
                    pass
                if mutation is not None:
                    assert (await asyncio.wait_for(mutation, 3)).status_code == 204
            assert model.requests == []
    on_the_host(root, scenario())


def test_credential_introspection_rotation_during_release_lock_wait_has_zero_io(api_db, sql_database, tmp_path, monkeypatch):
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            assert (await client.put("/api/credentials/wait-meta", headers=ALICE, json=body(sql_database))).status_code == 204
            key_entered, key_release, writing, commit = (asyncio.Event() for _ in range(4))
            resolve, authorize = host.secrets.resolve, service._authorize
            pause, checks = True, 0
            async def key(ref):
                nonlocal pause
                value = await resolve(ref)
                if ref == KEY_REF and pause:
                    pause = False
                    key_entered.set()
                    await key_release.wait()
                return value
            async def before_rotation_commit(uow, current):
                nonlocal checks
                found = await authorize(uow, current)
                if asyncio.current_task().get_name() == "0488-rotate-lock":
                    checks += 1
                    if checks == 3:  # real put's before_commit recheck; ciphertext/row lock retained
                        writing.set()
                        await commit.wait()
                return found
            monkeypatch.setattr(host.secrets, "resolve", key)
            monkeypatch.setattr(service, "_authorize", before_rotation_commit)
            calls = []
            class NeverRead:
                async def read(self, *args, **kwargs):
                    calls.append(True)
                    raise AssertionError("stale lock-wait binding reached native I/O")
            pending = asyncio.create_task(host_introspector(service, NeverRead()).introspect(actor, "wait-meta"))
            mutation = None
            try:
                await asyncio.wait_for(key_entered.wait(), 3)
                mutation = asyncio.create_task(client.put("/api/credentials/wait-meta", headers=ALICE,
                    json=body(sql_database, 0)), name="0488-rotate-lock")
                await asyncio.wait_for(writing.wait(), 3)
                key_release.set()
                async with host.engine.connect() as connection:
                    schema = host.engine.get_execution_options()["schema_translate_map"]["cap_credentials"]
                    blocked = False
                    for _ in range(200):
                        blocked = (await connection.execute(text("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE relation=to_regclass(:table) AND cardinality(pg_blocking_pids(pid)) > 0)"),
                            {"table": schema + ".sealed"})).scalar_one()
                        if blocked:
                            break
                        await asyncio.sleep(0)
                    assert blocked and not pending.done(), "release never waited on the actual credential row lock"
            finally:
                key_release.set()
                commit.set()
                result = await asyncio.wait_for(pending, 3)
                if mutation is not None:
                    assert (await asyncio.wait_for(mutation, 3)).status_code == 204
            assert not result.ok and result.metadata is None and calls == []
            assert model.requests == []
    on_the_host(root, scenario())


# A hang guard, not a behaviour: this test reaches the held COUNT only after nine native metadata reads, and each one opens a
# session whose read-only privilege check scans the whole catalog of the shared test Postgres (about 0.2 s per session
# with 25k relations and 800 schemas, 2.1 s in all, so 3 s failed under the full suite's parallel load).
HANG_GUARD_S = 30


def test_credential_introspection_uses_paired_ssh_custody_for_native_metadata(api_db, sql_database, tmp_path):
    from agentogami.adapters.sql import SqlSshRoute
    from agentogami.contracts import SecretRef
    from test_sql_ssh_custody import host_key
    root = credential_root(tmp_path, staff=True)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            ssh_value = json.dumps({"user": "relay_0488", "private_key": "synthetic-private-key-0488"})
            route = SqlSshRoute(SecretRef(secret="a-meta-ssh"), "0", "bastion.example.com", 22, host_key(), "10.1.2.3")
            assert (await client.put("/api/credentials/a-meta-ssh", headers=ALICE,
                json={"kind": "ssh", "value": ssh_value, "expected_revision": None})).status_code == 204
            payload = body(sql_database)
            payload["destination"]["ssh"] = {**asdict(route), "credential": route.credential.secret}
            assert (await client.put("/api/credentials/z-meta-db", headers=ALICE, json=payload)).status_code == 204
            entered, release = asyncio.Event(), asyncio.Event()
            opened = []
            class Relay:
                @asynccontextmanager
                async def open(self, declaration, port, credential):
                    assert declaration == route and port == sql_database.binding.destination.port
                    assert credential.reveal() == ssh_value
                    opened.append(declaration)
                    yield sql_database.binding.destination.host, port
            native = PostgresDriver(dev=True, ssh_tunnel=Relay())
            class HeldCount:
                async def read(self, destination, credential, query, statement, bound, **kwargs):
                    result = await native.read(destination, credential, query, statement, bound, **kwargs)
                    if 'COUNT(*) AS row_count' in statement and 'orders' in statement:
                        entered.set()
                        await release.wait()
                    return result
            pending = asyncio.create_task(host_introspector(service, HeldCount()).introspect(actor, "z-meta-db"))
            mutation = None
            try:
                await asyncio.wait_for(entered.wait(), HANG_GUARD_S)
                mutation = asyncio.create_task(client.put("/api/credentials/a-meta-ssh", headers=ALICE,
                    json={"kind": "ssh", "value": ssh_value, "expected_revision": 0}))
                async with host.engine.connect() as connection:
                    schema = host.engine.get_execution_options()["schema_translate_map"]["cap_credentials"]
                    blocked = False
                    for _ in range(200):
                        blocked = (await connection.execute(text("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE relation=to_regclass(:table) AND cardinality(pg_blocking_pids(pid)) > 0)"),
                            {"table": schema + ".sealed"})).scalar_one()
                        if blocked:
                            break
                        await asyncio.sleep(0)
                    assert blocked and not mutation.done(), "companion row escaped metadata custody"
            finally:
                release.set()
                result = await asyncio.wait_for(pending, HANG_GUARD_S)
                if mutation is not None:
                    assert (await asyncio.wait_for(mutation, HANG_GUARD_S)).status_code == 204
            assert result.ok and opened and result.metadata["schemas"][0]["name"] == sql_database.binding.destination.schema
            assert ssh_value not in json.dumps(result.metadata) and model.requests == []
    on_the_host(root, scenario())
