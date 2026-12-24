"""04.86: native authority/key and durable probe-observation ordering races."""
import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from test_sealed_pg_probe import sql_database, api_db, credential_api, credential_root, ALICE, on_the_host
from test_sealed_credentials import KEY_REF, KEY, VALUE
from agentogami.adapters.sql import PostgresDriver, SqlHelper
from agentogami.contracts import PolicySpec
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.revisions import record_revision

pytestmark = pytest.mark.postgres


def payload(case, revision=None):
    return {"value": case.credential.reveal(), "kind": "postgresql", "expected_revision": revision,
            "destination": asdict(case.binding.destination)}


async def metadata(client, ref):
    found = (await client.get("/api/credentials", headers=ALICE)).json()["credentials"]
    return next(row for row in found if row["ref"] == ref)


async def revoke(service, host, actor):
    async with host.units(scope_of(actor)) as uow:
        await record_revision(uow, actor.client_id, PolicySpec(roles={"no_credential_role": []}),
            author="credential-race-test", effective_at=service._kernel.clock())


@pytest.mark.parametrize("change", ["policy", "rotation"])
def test_credential_probe_rechecks_after_external_key_before_real_driver(api_db, sql_database, tmp_path, monkeypatch, change):
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            assert (await client.put("/api/credentials/key-race", headers=ALICE, json=payload(sql_database))).status_code == 204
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
            entered_driver = []
            real = PostgresDriver(dev=True)
            class ObservedDriver:
                async def probe(self, destination, credential):
                    entered_driver.append(destination)
                    await real.probe(destination, credential)
            service._probe_driver = ObservedDriver()
            pending = asyncio.create_task(client.post("/api/credentials/key-race/test", headers=ALICE))
            await asyncio.wait_for(entered.wait(), 3)
            try:
                if change == "policy":
                    await revoke(service, host, actor)  # must COMMIT while key lookup is paused
                else:
                    assert (await client.put("/api/credentials/key-race", headers=ALICE,
                        json=payload(sql_database, 0))).status_code == 204
            finally:
                release.set()
            response = await pending
            assert entered_driver == [], "a committed revocation/rotation during key lookup reached the real driver"
            if change == "policy":
                assert response.status_code == 404
            else:
                assert response.json() == {"ok": False, "error": "credential_changed"}
                row = await metadata(client, "key-race")
                assert row["revision"] == 1 and row["verified_read_only_at"] is None
            assert sql_database.credential.reveal() not in response.text and KEY not in response.text
            assert model.requests == []
    on_the_host(root, scenario())


def test_credential_probe_newer_writeable_observation_cannot_be_overwritten(api_db, sql_database, tmp_path, monkeypatch):
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            service._probe_driver = PostgresDriver(dev=True)
            assert (await client.put("/api/credentials/ordered", headers=ALICE, json=payload(sql_database))).status_code == 204
            observed, release = asyncio.Event(), asyncio.Event()
            original, calls = SqlHelper.probe, 0
            async def pause_old(helper, actor):
                nonlocal calls
                calls += 1
                first = calls == 1
                outcome = await original(helper, actor)
                if first:
                    assert outcome.ok, "A must observe actual readonly PostgreSQL before the GRANT"
                    observed.set()
                    await release.wait()  # real I/O/scoped locks ended; service CAS has not run
                return outcome
            monkeypatch.setattr(SqlHelper, "probe", pause_old)
            older = asyncio.create_task(client.post("/api/credentials/ordered/test", headers=ALICE))
            await asyncio.wait_for(observed.wait(), 3)
            try:
                sql_database.grant("INSERT")
                newer = await client.post("/api/credentials/ordered/test", headers=ALICE)
                assert newer.json() == {"ok": False, "error": "credential_not_readonly"}
                accepted = await metadata(client, "ordered")
                assert accepted["verified_read_only_at"] is None
            finally:
                release.set()
            stale = await older
            assert stale.json() == {"ok": False, "error": "probe_superseded"}
            assert await metadata(client, "ordered") == accepted
            assert accepted["last_test"] == "credential_not_readonly" and accepted["last_tested_at"]
            assert calls == 2 and model.requests == []
    on_the_host(root, scenario())


def test_credential_probe_timestamps_only_accepted_results_and_invalidates_old_claim(api_db, sql_database, tmp_path, monkeypatch):
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            instant = [datetime.now(timezone.utc)]
            service._kernel = replace(service._kernel, clock=lambda: instant[0])
            service._probe_driver = PostgresDriver(dev=True)
            assert (await client.put("/api/credentials/timed", headers=ALICE, json=payload(sql_database))).status_code == 204
            assert (await metadata(client, "timed")).get("last_tested_at", "missing") is None
            assert (await client.post("/api/credentials/timed/test", headers=ALICE)).json() == {"ok": True, "error": None, "tables": 2}
            verified = await metadata(client, "timed")
            assert verified["last_tested_at"] == instant[0].isoformat() == verified["verified_read_only_at"]
            entered, release = asyncio.Event(), asyncio.Event()
            original = host.secrets.resolve
            async def paused_key(ref):
                key = await original(ref)
                if ref == KEY_REF:
                    entered.set()
                    await release.wait()
                return key
            monkeypatch.setattr(host.secrets, "resolve", paused_key)
            instant[0] += timedelta(seconds=1)
            pending = asyncio.create_task(client.post("/api/credentials/timed/test", headers=ALICE))
            await asyncio.wait_for(entered.wait(), 3)
            try:
                testing = await metadata(client, "timed")
                assert testing["verified_read_only_at"] is None and testing["last_test"] == "testing"
                assert testing["last_tested_at"] == verified["last_tested_at"]
                sql_database.grant("INSERT")
            finally:
                release.set()
            assert (await pending).json() == {"ok": False, "error": "credential_not_readonly"}
            failed = await metadata(client, "timed")
            assert failed["last_tested_at"] == instant[0].isoformat() and failed["verified_read_only_at"] is None
            monkeypatch.setattr(host.secrets, "resolve", original)
            assert (await client.put("/api/credentials/timed", headers=ALICE, json=payload(sql_database, 0))).status_code == 204
            replaced = await metadata(client, "timed")
            assert replaced["last_tested_at"] is None and replaced["last_test"] is None
            instant[0] += timedelta(seconds=1)
            assert (await client.put("/api/credentials/unsupported", headers=ALICE,
                json={"value": VALUE, "kind": "http", "expected_revision": None})).status_code == 204
            assert (await client.post("/api/credentials/unsupported/test", headers=ALICE)).json() == {"ok": False, "error": "probe_unsupported"}
            unsupported = await metadata(client, "unsupported")
            assert unsupported["last_tested_at"] == instant[0].isoformat() and unsupported["verified_read_only_at"] is None
            assert VALUE not in str((verified, failed, unsupported)) and KEY not in str((verified, failed, unsupported))
            assert model.requests == []
    on_the_host(root, scenario())

@pytest.mark.parametrize("change", ["policy", "rotation"])
def test_credential_driver_scope_holds_policy_and_owned_row_until_io_ends(api_db, sql_database, tmp_path, change):
    from agentogami.kernel.policy.revisions import lock_name
    from agentogami.kernel.state.advisory import advisory_key
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            assert (await client.put("/api/credentials/held", headers=ALICE, json=payload(sql_database))).status_code == 204
            entered, release = asyncio.Event(), asyncio.Event()
            real = PostgresDriver(dev=True)
            class HeldDriver:
                async def probe(self, destination, credential):
                    await real.probe(destination, credential)
                    entered.set()
                    await release.wait()
            service._probe_driver = HeldDriver()
            pending = asyncio.create_task(client.post("/api/credentials/held/test", headers=ALICE))
            await asyncio.wait_for(entered.wait(), 3)
            mutation = asyncio.create_task(revoke(service, host, actor) if change == "policy" else
                client.put("/api/credentials/held", headers=ALICE, json=payload(sql_database, 0)))
            try:
                async with host.engine.connect() as connection:
                    for _ in range(100):
                        if change == "policy":
                            key = advisory_key(lock_name(actor.client_id))
                            blocked = (await connection.execute(text("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory' AND NOT granted AND classid::bigint=:high AND objid::bigint=:low)"),
                                {"high": (key >> 32) & 0xffffffff, "low": key & 0xffffffff})).scalar_one()
                        else:
                            schema = host.engine.get_execution_options()["schema_translate_map"]["cap_credentials"]
                            blocked = (await connection.execute(text("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE relation=to_regclass(:table) AND cardinality(pg_blocking_pids(pid)) > 0)"),
                                {"table": schema + ".sealed"})).scalar_one()
                        if blocked:
                            break
                        await asyncio.sleep(.01)
                    assert blocked and not mutation.done(), "credential authority locks ended before bounded driver I/O"
            finally:
                release.set()
                response = await pending
                changed = await mutation
            if change == "rotation":
                assert changed.status_code == 204
                assert response.json() == {"ok": False, "error": "credential_changed"}
            else:
                assert response.status_code == 404
            assert model.requests == []
    on_the_host(root, scenario())


def test_sealed_sql_read_uses_the_same_post_key_authority_scope(api_db, sql_database, tmp_path, monkeypatch):
    from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination
    from agentogami.contracts import SecretRef
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            assert (await client.put("/api/credentials/read-race", headers=ALICE, json=payload(sql_database))).status_code == 204
            entered, release = asyncio.Event(), asyncio.Event()
            original = host.secrets.resolve
            async def gated(ref):
                key = await original(ref)
                if ref == KEY_REF:
                    entered.set()
                    await release.wait()
                return key
            monkeypatch.setattr(host.secrets, "resolve", gated)
            entered_driver = []
            real = PostgresDriver(dev=True)
            class ObservedRead:
                async def read(self, *args):
                    entered_driver.append(True)
                    return await real.read(*args)
            async def allowed(*args):
                return True  # trusted row grant fixture; current credential policy remains mandatory
            binding = SqlBinding(actor.client_id, actor.tenant_id, actor.subject_id, SecretRef(secret="read-race"),
                "0", SqlDestination(**payload(sql_database)["destination"]))
            query = NamedQuery("orders", f"SELECT tenant_id,total FROM {sql_database.binding.destination.schema}.orders",
                {}, True, "tenant_id", 2, 1000)
            helper = SqlHelper(binding=binding, secrets=service._resolver(actor, "read-race", revision=0),
                driver=ObservedRead(), authorize_metadata=allowed, authorize_rows=allowed, queries=(query,))
            pending = asyncio.create_task(helper.read(actor, "orders", {}))
            await asyncio.wait_for(entered.wait(), 3)
            try:
                await revoke(service, host, actor)
            finally:
                release.set()
            outcome = await pending
            assert entered_driver == [], "a sealed SQL read bypassed post-key current authority"
            assert not outcome.ok and outcome.error == "database_unavailable"
            assert model.requests == []
    on_the_host(root, scenario())

@pytest.mark.parametrize("mismatch", ["version", "destination", "none"])
def test_sealed_sql_helper_requires_the_exact_owned_binding(api_db, sql_database, tmp_path, mismatch):
    from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination
    from agentogami.contracts import SecretRef
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            assert (await client.put("/api/credentials/binding", headers=ALICE, json=payload(sql_database))).status_code == 204
            destination = asdict(sql_database.binding.destination)
            if mismatch == "destination":
                destination["schema"] = "public"
            binding = SqlBinding(actor.client_id, actor.tenant_id, actor.subject_id, SecretRef(secret="binding"),
                "wrong" if mismatch == "version" else "0", SqlDestination(**destination))
            entered_driver = []
            real = PostgresDriver(dev=True)
            class ObservedRead:
                async def read(self, *args):
                    entered_driver.append(True)
                    return await real.read(*args)
            async def allowed(*args):
                return True  # fixed fixture grant cannot override sealed custody binding
            query = NamedQuery("orders", f"SELECT tenant_id,total FROM {sql_database.binding.destination.schema}.orders",
                {}, True, "tenant_id", 2, 1000)
            helper = SqlHelper(binding=binding, secrets=service._resolver(actor, "binding"), driver=ObservedRead(),
                authorize_metadata=allowed, authorize_rows=allowed, queries=(query,))
            outcome = await helper.read(actor, "orders", {})
            if mismatch == "none":
                assert entered_driver == [True] and outcome.ok and outcome.rows == ()
            else:
                assert entered_driver == [], "sealed custody released plaintext to a mismatched SQL binding"
                assert not outcome.ok and outcome.error == "database_unavailable"
            assert sql_database.credential.reveal() not in repr(outcome) and model.requests == []
    on_the_host(root, scenario())
