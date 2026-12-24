"""04.86: existing real PostgreSQL privilege probe through sealed host custody."""
import asyncio
from dataclasses import asdict
from pathlib import Path
import sys
import pytest
from test_sql_connector import sql_database

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hosts"))
from test_sealed_credentials import ALICE, api_db, credential_api, credential_root, on_the_host
from agentogami.adapters.sql import PostgresDriver

pytestmark = pytest.mark.postgres


def test_sealed_postgres_probe_rejects_writable_and_production_loopback(api_db, sql_database, tmp_path):
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            payload = {"value": sql_database.credential.reveal(), "kind": "postgresql", "expected_revision": None,
                       "destination": asdict(sql_database.binding.destination)}
            assert (await client.put("/api/credentials/pg", headers=ALICE, json=payload)).status_code == 204
            # Default production driver has the public-address guard. No request
            # can turn on dev, TLS bypass, tunnelling, or loopback access.
            refused = (await client.post("/api/credentials/pg/test", headers=ALICE)).json()
            assert refused["ok"] is False
            app.state.credentials._probe_driver = PostgresDriver(dev=True)  # trusted test assembly only
            success = (await client.post("/api/credentials/pg/test", headers=ALICE)).json()
            assert success == {"ok": True, "error": None, "tables": 2}
            listing = (await client.get("/api/credentials", headers=ALICE)).json()["credentials"]
            assert next(row for row in listing if row["ref"] == "pg")["verified_read_only_at"]
            sql_database.grant("INSERT")
            failed = (await client.post("/api/credentials/pg/test", headers=ALICE)).json()
            assert failed == {"ok": False, "error": "credential_not_readonly"}
            listing = (await client.get("/api/credentials", headers=ALICE)).json()["credentials"]
            assert next(row for row in listing if row["ref"] == "pg")["verified_read_only_at"] is None
            assert sql_database.credential.reveal() not in str((listing, success, failed))
            assert model.requests == []
    on_the_host(root, scenario())


def test_sealed_postgres_probe_rotation_cannot_certify_replacement(api_db, sql_database, tmp_path, monkeypatch):
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            payload = {"value": sql_database.credential.reveal(), "kind": "postgresql", "expected_revision": None,
                       "destination": asdict(sql_database.binding.destination)}
            assert (await client.put("/api/credentials/race", headers=ALICE, json=payload)).status_code == 204
            entered, release = asyncio.Event(), asyncio.Event()
            driver = PostgresDriver(dev=True)
            from agentogami.adapters.sql import SqlHelper
            original = SqlHelper.probe
            async def paused(helper, actor):
                outcome = await original(helper, actor)
                entered.set()
                await release.wait()  # completed real I/O, before service result CAS
                return outcome
            monkeypatch.setattr(SqlHelper, "probe", paused)
            app.state.credentials._probe_driver = driver
            probe = asyncio.create_task(client.post("/api/credentials/race/test", headers=ALICE))
            await asyncio.wait_for(entered.wait(), 3)
            try:
                assert (await client.put("/api/credentials/race", headers=ALICE,
                    json={**payload, "expected_revision": 0})).status_code == 204
            finally:
                release.set()
            assert (await probe).json() == {"ok": False, "error": "credential_changed"}
            listing = (await client.get("/api/credentials", headers=ALICE)).json()["credentials"]
            row = next(row for row in listing if row["ref"] == "race")
            assert row["revision"] == 1 and row["verified_read_only_at"] is None and row["last_test"] is None
    on_the_host(root, scenario())


def test_sealed_postgres_probe_numeric_echo_exception_is_sanitized(api_db, sql_database, tmp_path, caplog):
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            assert (await client.put("/api/credentials/numeric", headers=ALICE,
                json={"value": "12345", "kind": "postgresql", "expected_revision": None,
                      "destination": asdict(sql_database.binding.destination)})).status_code == 204
            class EchoingError:
                async def probe(self, destination, credential):
                    raise RuntimeError("backend echoed " + credential.reveal())
            app.state.credentials._probe_driver = EchoingError()
            response = await client.post("/api/credentials/numeric/test", headers=ALICE)
            assert response.json() == {"ok": False, "error": "database_unavailable"}
            assert "12345" not in response.text and "12345" not in caplog.text
            assert "rows" not in response.json()
    on_the_host(root, scenario())
