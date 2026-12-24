"""The database card says what is true: a check counts the tables the login sees, a schema with none is not a working
connection, and a change of schema alone keeps the stored login (any other change of address asks for it again)."""
from dataclasses import asdict
from pathlib import Path
import json
import sys

import pytest
from psycopg import sql

from test_api import ALICE, BOB, api_db, on_the_host
from test_credential_introspection import host_introspector, sql_database
from test_sealed_credentials import credential_api, credential_root

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapters"))
from agentogami.adapters.sql import PostgresDriver

pytestmark = pytest.mark.postgres


@pytest.fixture
def cafe(sql_database):
    """A second schema of the same database that the login may enter: `cafe` with one table it reads, `bare` with none."""
    case = sql_database
    base = case.binding.destination.schema
    names = {"cafe": base + "_cafe", "bare": base + "_bare"}
    role = sql.Identifier(case.role)
    for name in names.values():
        case.admin.execute(sql.SQL("CREATE SCHEMA {}; GRANT USAGE ON SCHEMA {} TO {}").format(
            sql.Identifier(name), sql.Identifier(name), role))
    case.admin.execute(sql.SQL("CREATE TABLE {}.tables (id int); GRANT SELECT ON {}.tables TO {}; CREATE TABLE {}.hidden "
        "(id int)").format(sql.Identifier(names["cafe"]), sql.Identifier(names["cafe"]), role, sql.Identifier(names["bare"])))
    try:
        yield names
    finally:
        for name in names.values():
            case.admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


def destination(case, **changes):
    return {**asdict(case.binding.destination), **changes}


async def stored(client, case, schema=None):
    body = {"value": case.credential.reveal(), "kind": "postgresql", "expected_revision": None,
            "destination": destination(case, **({} if schema is None else {"schema": schema}))}
    assert (await client.put("/api/credentials/db", headers=ALICE, json=body)).status_code == 204


async def card(client):
    return (await client.get("/api/credentials", headers=ALICE)).json()["credentials"][0]


def test_a_change_of_schema_alone_keeps_the_stored_login(api_db, sql_database, cafe, tmp_path):
    root = credential_root(tmp_path)
    case = sql_database

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            app.state.credentials._probe_driver = PostgresDriver(dev=True)
            await stored(client, case)
            before = await card(client)
            answer = await client.put("/api/credentials/db", headers=ALICE, json={"kind": "postgresql",
                "expected_revision": 0, "destination": destination(case, schema=cafe["cafe"])})
            assert answer.status_code == 204, answer.text
            after = await card(client)
            assert after["destination"]["schema"] == cafe["cafe"] and after["revision"] == 1
            assert after["verified_read_only_at"] is None and after["dedicated"] is False   # a new address is checked anew
            assert (after["entered_by"], after["entered_at"]) == (before["entered_by"], before["entered_at"])
            tested = (await client.post("/api/credentials/db/test", headers=ALICE)).json()
            assert tested["ok"] is True and tested["tables"] == 1, tested
            actor = (await app.state.credentials._authority.current(host.settings.client_id, "t1", "u1")).principal
            result = await host_introspector(app.state.credentials).introspect(actor, "db")
            assert [t["name"] for t in result.metadata["schemas"][0]["tables"]] == ["tables"], result.error
    on_the_host(root, scenario())


@pytest.mark.parametrize("change", [{"host": "other.example.com"}, {"port": 6543}, {"database": "another"}, {},
                                    {"ssh": {"credential": "bastion", "credential_version": "0",
                                             "bastion_host": "bastion.example.com", "bastion_port": 22,
                                             "host_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4"
                                                         "eHh4eHh4eHh4", "target_ip": "10.1.2.3"}}])
def test_a_stored_login_never_follows_any_other_change_of_address(api_db, sql_database, tmp_path, change):
    root = credential_root(tmp_path, staff=True)
    case = sql_database

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            await stored(client, case)
            moved = destination(case, **change, **({"schema": "public"} if change else {}))   # {}: nothing changed at all
            answer = await client.put("/api/credentials/db", headers=ALICE,
                json={"kind": "postgresql", "expected_revision": 0, "destination": moved})
            assert answer.status_code == 422 and answer.json()["detail"] == "credential_login_needed", answer.text
            row = await card(client)
            assert row["revision"] == 0 and row["destination"] == destination(case)
    on_the_host(root, scenario())


def test_a_save_without_a_login_needs_the_owners_own_stored_database_login(api_db, sql_database, tmp_path):
    root = credential_root(tmp_path)
    case = sql_database
    other = destination(case, schema="public")

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            nothing = {"kind": "postgresql", "expected_revision": None, "destination": other}
            assert (await client.put("/api/credentials/db", headers=ALICE, json=nothing)).status_code == 422
            await stored(client, case)
            keep = {"kind": "postgresql", "expected_revision": 0, "destination": other}
            assert (await client.put("/api/credentials/db", headers=BOB, json=keep)).status_code == 404
            assert (await client.put("/api/credentials/db", headers=ALICE,
                json={**keep, "expected_revision": 3})).status_code == 409
            assert (await client.put("/api/credentials/db", headers=ALICE,
                json={"kind": "http", "expected_revision": 0})).status_code == 422
            assert (await card(client))["revision"] == 0
    on_the_host(root, scenario())


@pytest.mark.parametrize("schema,error", [("bare", "database_schema_empty"), ("missing", "credential_scope_unavailable")])
def test_a_schema_where_the_login_sees_nothing_is_not_a_working_connection(api_db, sql_database, cafe, tmp_path, schema,
                                                                             error):
    root = credential_root(tmp_path)
    case = sql_database

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            app.state.credentials._probe_driver = PostgresDriver(dev=True)
            await stored(client, case, cafe.get(schema, "no_such_schema"))
            answer = (await client.post("/api/credentials/db/test", headers=ALICE)).json()
            assert answer["ok"] is False and answer["error"] == error, answer
            assert "schema" in answer["message"] and case.role not in json.dumps(answer)
            assert (await card(client))["verified_read_only_at"] is None
    on_the_host(root, scenario())


def test_a_failed_layout_read_says_which_stage_in_the_hosts_own_words(api_db, sql_database, cafe, tmp_path):
    """The card's layout button and the Brain get the same sentence as the check."""
    root = credential_root(tmp_path)
    case = sql_database

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            app.state.credential_introspection._driver = PostgresDriver(dev=True)
            await stored(client, case, "no_such_schema")
            answer = (await client.post("/api/credentials/db/metadata", headers=ALICE)).json()
            assert answer["error"] == "credential_scope_unavailable" and "schema" in answer["message"], answer
    on_the_host(root, scenario())
