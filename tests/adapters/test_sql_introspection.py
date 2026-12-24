"""T04.88a fixed trusted metadata: real SELECT-only Postgres, never row data."""
import importlib
import json
import time
from types import SimpleNamespace

import pytest
from psycopg import sql

from agentogami.adapters.sql import PostgresDriver, SqlBinding, SqlDestination, SqlRefused
from agentogami.contracts import SecretRef
from agentogami.testing.db import run_async
from test_sql_connector import FixedSecrets, allowed, principal, sql_database


def introspector(case, **changes):
    try:
        service = importlib.import_module("agentogami.adapters.sql.introspection").SqlIntrospector
    except ModuleNotFoundError:
        pytest.fail("fixed trusted schema/count introspection is missing", pytrace=False)
    options = dict(binding=case.binding, secrets=FixedSecrets(case.credential),
        driver=PostgresDriver(dev=True), authorize_metadata=allowed)
    options.update(changes)
    return service(**options)


@pytest.mark.postgres
def test_introspection_returns_schema_and_counts_only(sql_database):
    case = sql_database
    schema = case.binding.destination.schema
    case.admin.execute(sql.SQL("ALTER TABLE {}.orders ADD PRIMARY KEY (total)").format(sql.Identifier(schema)))
    table = sql.Identifier(schema, 'child";--')
    case.admin.execute(sql.SQL("CREATE TABLE {} (id int PRIMARY KEY, parent int REFERENCES {}.orders(total), marker text DEFAULT 'DO_NOT_RETURN_DEFAULT')").format(table, sql.Identifier(schema)))
    case.admin.execute(sql.SQL("INSERT INTO {} VALUES (1,10,'PLANTED_ROW_MUST_NEVER_LEAVE')").format(table))
    case.admin.execute(sql.SQL('GRANT SELECT ON {} TO {}').format(table, sql.Identifier(case.role)))
    try:
        result = run_async(introspector(case).introspect(principal()))
        assert result.ok, result.error
        assert result.untrusted
        metadata = result.metadata
        assert metadata["engine"] == "postgresql"
        assert [s["name"] for s in metadata["schemas"]] == [schema]
        tables = {table["name"]: table for table in metadata["schemas"][0]["tables"]}
        assert tables["orders"]["row_count"] == 4  # exact role visibility; no invented tenant predicate
        assert tables["orders"]["primary_keys"] == ["total"]
        assert tables['child";--']["columns"] == [
            {"name": "id", "type": "integer", "nullable": False},
            {"name": "parent", "type": "integer", "nullable": True},
            {"name": "marker", "type": "text", "nullable": True}]
        assert tables['child";--']["foreign_keys"] == [{"column": "parent", "ref_schema": schema,
            "ref_table": "orders", "ref_column": "total"}]
        assert tables['child";--']["row_count"] == 1
        payload = json.dumps(metadata)
        assert "PLANTED_ROW_MUST_NEVER_LEAVE" not in payload and "DO_NOT_RETURN_DEFAULT" not in payload
        assert '"rows"' not in payload
    finally:
        case.admin.execute(sql.SQL('DROP TABLE {}').format(table))


def test_fixed_metadata_authority_errors_are_opaque():
    binding = SqlBinding("client-a", "tenant-a", "staff-a", SecretRef(secret="meta"), "0",
        SqlDestination("db.example.com", 5432, "customer", "public"))
    async def hostile_authority(*args):
        raise SqlRefused("query_cancelled")
    case = SimpleNamespace(binding=binding, credential=None)
    result = run_async(introspector(case, authorize_metadata=hostile_authority).introspect(principal()))
    assert result.error == "database_unavailable" and result.metadata is None


@pytest.mark.parametrize("change", [{"client_id": "other"}, {"tenant_id": "other"}, {"subject_id": "other"}, {}])
def test_fixed_metadata_denied_scope_never_resolves_or_grants_rows(change):
    binding = SqlBinding("client-a", "tenant-a", "staff-a", SecretRef(secret="meta"), "0",
        SqlDestination("db.example.com", 5432, "customer", "public"))
    calls = []
    class Resolver:
        async def resolve(self, ref):
            calls.append(ref)
            raise AssertionError("scope denial resolved a credential")
    async def denied(*args):
        return False
    case = SimpleNamespace(binding=binding, credential=None)
    tool = introspector(case, secrets=Resolver(), authorize_metadata=allowed if change else denied)
    result = run_async(tool.introspect(principal(**change)))
    assert result.error == ("scope_refused" if change else "metadata_not_approved")
    assert result.metadata is None and calls == []
    row = run_async(tool.read(principal(), "fixed_metadata", {}))
    assert row.error == "rows_not_approved" and calls == []


@pytest.mark.postgres
@pytest.mark.parametrize("change", ["write", "scope"])
def test_fixed_metadata_fresh_native_verification_after_catalog(sql_database, change):
    case = sql_database
    native, calls = PostgresDriver(dev=True), []
    class ChangeAfterCatalog:
        async def read(self, *args, **kwargs):
            calls.append(True)
            result = await native.read(*args, **kwargs)
            if len(calls) == 1:
                if change == "write":
                    case.grant("UPDATE")
                else:
                    case.admin.execute(sql.SQL("REVOKE USAGE ON SCHEMA {} FROM {}").format(
                        sql.Identifier(case.binding.destination.schema), sql.Identifier(case.role)))
            return result
    result = run_async(introspector(case, driver=ChangeAfterCatalog()).introspect(principal()))
    assert not result.ok and result.metadata is None
    assert result.error == ("credential_not_readonly" if change == "write" else "credential_scope_unavailable")
    assert len(calls) == 2


@pytest.mark.postgres
def test_fixed_metadata_composite_keys_role_visibility_and_rls_counts(sql_database):
    case = sql_database
    schema = case.binding.destination.schema
    parent, child, hidden = (sql.Identifier(schema, name) for name in ("parent", "child", "hidden"))
    case.admin.execute(sql.SQL("CREATE TABLE {} (z int, a int, PRIMARY KEY(z,a)); CREATE TABLE {} (x int, y int, FOREIGN KEY(x,y) REFERENCES {}(z,a)); CREATE TABLE {} (marker text)").format(parent, child, parent, hidden))
    case.admin.execute(sql.SQL("GRANT SELECT ON {},{} TO {}").format(parent, child, sql.Identifier(case.role)))
    case.admin.execute(sql.SQL("ALTER TABLE {}.orders ENABLE ROW LEVEL SECURITY").format(sql.Identifier(schema)))
    case.admin.execute(sql.SQL("CREATE POLICY own_rows ON {}.orders TO {} USING (tenant_id='tenant-a')").format(sql.Identifier(schema), sql.Identifier(case.role)))
    try:
        result = run_async(introspector(case).introspect(principal()))
        assert result.ok, result.error
        tables = {t["name"]: t for t in result.metadata["schemas"][0]["tables"]}
        assert "hidden" not in tables
        assert tables["orders"]["row_count"] == 3
        assert tables["parent"]["primary_keys"] == ["z", "a"]
        assert tables["child"]["foreign_keys"] == [
            {"column": "x", "ref_schema": schema, "ref_table": "parent", "ref_column": "z"},
            {"column": "y", "ref_schema": schema, "ref_table": "parent", "ref_column": "a"}]
    finally:
        case.admin.execute(sql.SQL("DROP TABLE {},{},{}").format(child, parent, hidden))


@pytest.mark.postgres
def test_fixed_metadata_has_no_default_hundred_column_truncation(sql_database):
    case = sql_database
    table = sql.Identifier(case.binding.destination.schema, "wide")
    case.admin.execute(sql.SQL("CREATE TABLE {} ({})").format(table,
        sql.SQL(",").join(sql.SQL("{} int").format(sql.Identifier("c" + str(i))) for i in range(110))))
    case.admin.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(table, sql.Identifier(case.role)))
    try:
        result = run_async(introspector(case).introspect(principal()))
        assert result.ok, result.error
        wide = next(t for t in result.metadata["schemas"][0]["tables"] if t["name"] == "wide")
        assert len(wide["columns"]) == 110
    finally:
        case.admin.execute(sql.SQL("DROP TABLE {}").format(table))


@pytest.mark.postgres
def test_fixed_metadata_catalog_overflow_is_an_explicit_refusal(sql_database, monkeypatch):
    module = importlib.import_module("agentogami.adapters.sql.introspection")
    monkeypatch.setattr(module, "_NODES", 1)  # native cap+1 detects the fixture's two tables
    result = run_async(introspector(sql_database).introspect(principal()))
    assert result.error == "result_bounds_exceeded" and result.metadata is None


@pytest.mark.postgres
def test_fixed_metadata_catalog_names_cannot_expose_credentials(sql_database):
    case = sql_database
    table = sql.Identifier(case.binding.destination.schema, json.loads(case.credential.reveal())["password"])
    case.admin.execute(sql.SQL("CREATE TABLE {} (id int)").format(table))
    case.admin.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(table, sql.Identifier(case.role)))
    try:
        result = run_async(introspector(case).introspect(principal()))
        assert result.error == "result_credential_refused" and result.metadata is None
    finally:
        case.admin.execute(sql.SQL("DROP TABLE {}").format(table))


@pytest.mark.parametrize("destination", [SqlDestination("db.example.com", 5432, "customer", "pg_catalog"),
    SqlDestination("db.example.com", 3306, "customer", "other", "mysql"),
    SqlDestination("db.example.com", 3306, "mysql", "mysql", "mysql")])
def test_fixed_metadata_system_or_unsupported_scope_fails_closed(destination):
    binding = SqlBinding("client-a", "tenant-a", "staff-a", SecretRef(secret="meta"), "0", destination)
    case = SimpleNamespace(binding=binding, credential=None)
    result = run_async(introspector(case).introspect(principal()))
    assert result.error == "credential_scope_unavailable" and result.metadata is None


def observed_connections(monkeypatch, case):
    """Every connection of the client's role and every statement it sends, as the server receives them."""
    import psycopg
    connections, statements = [], []
    original = psycopg.AsyncConnection.execute

    async def observed(conn, statement, *args, **kwargs):
        if conn.info.user == case.role:
            if conn not in connections:
                connections.append(conn)
            statements.append(str(statement))
        return await original(conn, statement, *args, **kwargs)
    monkeypatch.setattr(psycopg.AsyncConnection, "execute", observed)
    return connections, statements


@pytest.fixture
def many(sql_database):
    """`make(count)`: `count` more tables in the login's schema, each with a primary key, a key to `t0000` and two rows."""
    case = sql_database
    schema = case.binding.destination.schema
    made = []

    def name(index):
        return sql.Identifier(schema, f"t{index:04d}")

    def make(count):
        for index in range(len(made), count):
            parent = sql.SQL(" REFERENCES {}(id)").format(name(0)) if index else sql.SQL("")
            case.admin.execute(sql.SQL("CREATE TABLE {} (id int PRIMARY KEY, parent int{}, note text)").format(
                name(index), parent))
            case.admin.execute(sql.SQL("INSERT INTO {} VALUES (1,NULL,'a'),(2,1,'b')").format(name(index)))
            case.admin.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(name(index), sql.Identifier(case.role)))
            made.append(index)
    try:
        yield make
    finally:
        for index in reversed(made):
            case.admin.execute(sql.SQL("DROP TABLE {}").format(name(index)))


@pytest.mark.postgres
def test_fixed_metadata_reads_do_not_grow_with_the_number_of_tables(sql_database, many, monkeypatch):
    connections, statements = observed_connections(monkeypatch, sql_database)
    seen = []
    for count in (3, 60):
        many(count)
        connections.clear(), statements.clear()
        result = run_async(introspector(sql_database).introspect(principal()))
        assert result.ok, result.error
        tables = {t["name"]: t for t in result.metadata["schemas"][0]["tables"]}
        assert len(tables) == count + 2   # `orders` and the fixture's probe table
        assert len(connections) == 1 and connections[0].closed
        seen.append(len(statements))
    assert seen[0] == seen[1], f"{seen[0]} statements for 5 tables, {seen[1]} for 62"
    last = tables["t0059"]
    assert last["row_count"] == 2 and "row_count_estimated" not in last
    assert last["primary_keys"] == ["id"] and [c["name"] for c in last["columns"]] == ["id", "parent", "note"]
    assert last["foreign_keys"] == [{"column": "parent", "ref_schema": sql_database.binding.destination.schema,
                                     "ref_table": "t0000", "ref_column": "id"}]


@pytest.mark.postgres
def test_fixed_metadata_row_counts_are_exact_when_small_estimated_when_large_and_never_zero_when_unknown(
        sql_database, monkeypatch):
    module = importlib.import_module("agentogami.adapters.sql.introspection")
    monkeypatch.setattr(module, "EXACT_COUNT_ROWS", 50, raising=False)
    case = sql_database
    schema, role = case.binding.destination.schema, sql.Identifier(case.role)
    names = {"small": 7, "large": 400, "unanalysed_large": 400, "stale_empty": 30, "stale_grown": 400, "empty": 0}
    for name, rows in names.items():
        table = sql.Identifier(schema, name)
        case.admin.execute(sql.SQL("CREATE TABLE {} (id int) WITH (autovacuum_enabled=false)").format(table))
        case.admin.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(table, role))
        if name.startswith("stale"):
            if name == "stale_grown":
                case.admin.execute(sql.SQL("INSERT INTO {} SELECT generate_series(1,5)").format(table))
            case.admin.execute(sql.SQL("ANALYZE {}").format(table))   # the statistics now say 0 rows, or 5
            rows -= 5 if name == "stale_grown" else 0
        case.admin.execute(sql.SQL("INSERT INTO {} SELECT generate_series(1,{})").format(table, sql.Literal(rows)))
        if name in ("small", "large"):
            case.admin.execute(sql.SQL("ANALYZE {}").format(table))
    try:
        result = run_async(introspector(case).introspect(principal()))
        assert result.ok, result.error
        tables = {t["name"]: t for t in result.metadata["schemas"][0]["tables"]}
        counts = {name: (tables[name]["row_count"], tables[name].get("row_count_estimated", False)) for name in names}
        assert counts == {"small": (7, False), "large": (400, True), "unanalysed_large": (None, False),
                          "stale_empty": (30, False), "stale_grown": (None, False), "empty": (0, False)}
    finally:
        for name in names:
            case.admin.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(schema, name)))


@pytest.mark.postgres
def test_fixed_metadata_row_security_tables_are_never_estimated_from_every_rows_statistics(sql_database, monkeypatch):
    module = importlib.import_module("agentogami.adapters.sql.introspection")
    monkeypatch.setattr(module, "EXACT_COUNT_ROWS", 50, raising=False)
    case = sql_database
    schema, role = case.binding.destination.schema, sql.Identifier(case.role)
    mine, theirs = sql.Identifier(schema, "mine"), sql.Identifier(schema, "theirs")
    for table, visible in ((mine, 9), (theirs, 200)):
        case.admin.execute(sql.SQL("CREATE TABLE {} (id int) WITH (autovacuum_enabled=false); INSERT INTO {} "
                                   "SELECT generate_series(1,400); ANALYZE {}; ALTER TABLE {} ENABLE ROW LEVEL SECURITY")
                           .format(table, table, table, table))
        case.admin.execute(sql.SQL("CREATE POLICY part ON {} TO {} USING (id <= {})").format(table, role, sql.Literal(visible)))
        case.admin.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(table, role))
    try:
        result = run_async(introspector(case).introspect(principal()))
        assert result.ok, result.error
        tables = {t["name"]: t for t in result.metadata["schemas"][0]["tables"]}
        assert (tables["mine"]["row_count"], tables["mine"].get("row_count_estimated")) == (9, None)
        assert tables["theirs"]["row_count"] is None   # over the count's bound: unknown, never the 400 the login may not see
    finally:
        case.admin.execute(sql.SQL("DROP TABLE {},{}").format(mine, theirs))


@pytest.mark.postgres
def test_fixed_metadata_a_slow_count_is_cut_and_never_fails_the_read(sql_database, monkeypatch):
    module = importlib.import_module("agentogami.adapters.sql.introspection")
    monkeypatch.setattr(module, "COUNT_MS", 300, raising=False)
    case = sql_database
    schema, role = case.binding.destination.schema, sql.Identifier(case.role)
    quick = sql.Identifier(schema, "quick")
    case.admin.execute(sql.SQL("CREATE TABLE {} (id int); INSERT INTO {} VALUES (1); GRANT SELECT ON {} TO {}").format(
        quick, quick, quick, role))
    case.admin.execute(sql.SQL("ALTER TABLE {}.orders ENABLE ROW LEVEL SECURITY").format(sql.Identifier(schema)))
    case.admin.execute(sql.SQL("CREATE POLICY slow_count ON {}.orders TO {} USING (pg_catalog.pg_sleep(2) IS NOT NULL)").format(
        sql.Identifier(schema), role))
    secured = sql.Identifier(schema, "secured")
    case.admin.execute(sql.SQL("CREATE TABLE {} (id int); INSERT INTO {} VALUES (1),(2); GRANT SELECT ON {} TO {}; "
                               "ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(secured, secured, secured, role, secured))
    case.admin.execute(sql.SQL("CREATE POLICY everything ON {} TO {} USING (true)").format(secured, role))
    connections, _ = observed_connections(monkeypatch, case)
    try:
        started = time.monotonic()
        result = run_async(introspector(case).introspect(principal()))
        assert result.ok, result.error
        assert time.monotonic() - started < 5
        tables = {t["name"]: t for t in result.metadata["schemas"][0]["tables"]}
        assert tables["orders"]["row_count"] is None and tables["orders"]["columns"]
        assert tables["quick"]["row_count"] == 1
        assert tables["secured"]["row_count"] == 2   # its own count, after the batch with the slow one was cut
        assert len(connections) == 1 and connections[0].closed
    finally:
        case.admin.execute(sql.SQL("DROP TABLE {},{}").format(quick, secured))


@pytest.mark.postgres
def test_fixed_metadata_a_slow_catalog_read_obeys_one_total_deadline(sql_database, monkeypatch):
    module = importlib.import_module("agentogami.adapters.sql.introspection")
    monkeypatch.setattr(module, "_PG_COLUMNS", "SELECT pg_catalog.pg_sleep(5) AS name, %(schema)s AS schema")
    monkeypatch.setattr(module, "_TIMEOUT_MS", 900)
    connections, _ = observed_connections(monkeypatch, sql_database)
    started = time.monotonic()
    result = run_async(introspector(sql_database).introspect(principal()))
    assert result.error == "query_cancelled" and result.metadata is None
    assert time.monotonic() - started < 2
    assert connections and all(conn.closed for conn in connections)


@pytest.mark.postgres
@pytest.mark.parametrize("change", ["write", "scope"])
def test_fixed_metadata_one_session_verifies_the_login_before_any_catalog_read(sql_database, monkeypatch, change):
    case = sql_database
    if change == "write":
        case.grant("UPDATE")
    else:
        case.admin.execute(sql.SQL("REVOKE USAGE ON SCHEMA {} FROM {}").format(
            sql.Identifier(case.binding.destination.schema), sql.Identifier(case.role)))
    connections, statements = observed_connections(monkeypatch, case)
    result = run_async(introspector(case).introspect(principal()))
    assert result.error == ("credential_not_readonly" if change == "write" else "credential_scope_unavailable")
    assert result.metadata is None
    assert not any("relkind IN ('r','p') AND (" in s or "COUNT(*)" in s for s in statements)
    assert connections and all(conn.closed for conn in connections)


@pytest.mark.postgres
def test_fixed_metadata_includes_column_select_role_visibility(sql_database):
    case = sql_database
    table = sql.Identifier(case.binding.destination.schema, "column_reader")
    case.admin.execute(sql.SQL("CREATE TABLE {} (visible int, hidden text); INSERT INTO {} VALUES (1,'PRIVATE_CELL')").format(table, table))
    case.admin.execute(sql.SQL("GRANT SELECT(visible) ON {} TO {}").format(table, sql.Identifier(case.role)))
    try:
        result = run_async(introspector(case).introspect(principal()))
        assert result.ok, result.error
        tables = {t["name"]: t for t in result.metadata["schemas"][0]["tables"]}
        assert "column_reader" in tables, "a selectable table was silently omitted from role-visible metadata"
        assert tables["column_reader"]["columns"] == [{"name": "visible", "type": "integer", "nullable": True}]
        assert tables["column_reader"]["row_count"] == 1
        assert "PRIVATE_CELL" not in json.dumps(result.metadata)
    finally:
        case.admin.execute(sql.SQL("DROP TABLE {}").format(table))


@pytest.mark.postgres
@pytest.mark.parametrize("boundary", ["hidden_source", "hidden_target_column", "hidden_target_table", "hidden_target_schema", "allowed_target"])
def test_fixed_metadata_keys_obey_complete_role_visibility(sql_database, boundary):
    case = sql_database
    schema = case.binding.destination.schema
    other = schema + "_keys"
    parent = sql.Identifier(other, "private_parent")
    child = sql.Identifier(schema, "key_reader")
    role = sql.Identifier(case.role)
    case.admin.execute(sql.SQL("CREATE SCHEMA {}; REVOKE ALL ON SCHEMA {} FROM PUBLIC").format(
        sql.Identifier(other), sql.Identifier(other)))
    try:
        case.admin.execute(sql.SQL("CREATE TABLE {} (private_id int, second_id int, PRIMARY KEY(private_id,second_id)); "
            "CREATE TABLE {} (visible int, hidden_pk int, hidden_fk int, PRIMARY KEY(visible,hidden_pk), "
            "FOREIGN KEY(visible,hidden_fk) REFERENCES {}(private_id,second_id))").format(parent, child, parent))
        source = "visible" if boundary == "hidden_source" else "visible,hidden_pk,hidden_fk"
        case.admin.execute(sql.SQL("GRANT SELECT({}) ON {} TO {}").format(sql.SQL(source), child, role))
        if boundary != "hidden_target_schema":
            case.admin.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(other), role))
        if boundary != "hidden_target_table":
            target = "private_id" if boundary == "hidden_target_column" else "private_id,second_id"
            case.admin.execute(sql.SQL("GRANT SELECT({}) ON {} TO {}").format(sql.SQL(target), parent, role))
        result = run_async(introspector(case).introspect(principal()))
        assert result.ok, result.error
        table = next(t for t in result.metadata["schemas"][0]["tables"] if t["name"] == "key_reader")
        assert table["primary_keys"] == ([] if boundary == "hidden_source" else ["visible", "hidden_pk"])
        expected = [{"column": "visible", "ref_schema": other, "ref_table": "private_parent", "ref_column": "private_id"},
            {"column": "hidden_fk", "ref_schema": other, "ref_table": "private_parent", "ref_column": "second_id"}]
        assert table["foreign_keys"] == (expected if boundary == "allowed_target" else []), "inaccessible key metadata escaped column/schema visibility"
        assert table["row_count"] == 0
        if boundary == "hidden_source":
            assert [c["name"] for c in table["columns"]] == ["visible"]
    finally:
        case.admin.execute(sql.SQL("DROP TABLE IF EXISTS {}; DROP SCHEMA {} CASCADE").format(child, sql.Identifier(other)))


@pytest.mark.postgres
def test_fixed_metadata_postgres_percent_identifier_counts_are_parameterless(sql_database):
    case = sql_database
    name = 'percent%table";--'
    table = sql.Identifier(case.binding.destination.schema, name)
    case.admin.execute(sql.SQL("CREATE TABLE {} (id int); INSERT INTO {} VALUES (1),(2); GRANT SELECT ON {} TO {}").format(
        table, table, table, sql.Identifier(case.role)))
    try:
        result = run_async(introspector(case).introspect(principal()))
        assert result.ok, result.error
        tables = {t["name"]: t for t in result.metadata["schemas"][0]["tables"]}
        assert tables[name]["row_count"] == 2
        assert tables["orders"]["row_count"] == 4
    finally:
        case.admin.execute(sql.SQL("DROP TABLE {}").format(table))
