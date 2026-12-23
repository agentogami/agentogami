"""T04.07 trusted SQL boundaries; no live provider or external database."""
import asyncio
from contextlib import contextmanager
import pytest
import json
import os
import socket
from urllib.parse import quote
from uuid import uuid4
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from uuid import UUID

import psycopg
from psycopg import sql as pgsql

from agentogami.adapters.sql import NamedQuery, PostgresDriver, SqlBinding, SqlDestination, SqlHelper
from agentogami.adapters.sql import SqlRefused, SqlResult, safe_result
from agentogami.adapters.sql.postgres import trust_store
from agentogami.contracts import Principal, PrincipalKind, Secret, SecretRef
from agentogami.testing.db import isolated_schema, run_async


def test_sql_connector_requires_tenant_predicate():
    with pytest.raises(ValueError, match="tenant"):
        NamedQuery(name="orders", sql="SELECT total FROM orders", parameters={},
                   tenant_scoped=True, tenant_column=None, row_cap=100, timeout_ms=1000)


def test_named_query_binds_parameters_only():
    query = NamedQuery(name="orders", sql="SELECT tenant_id, total FROM orders WHERE label = %(label)s",
                       parameters={"label": str}, tenant_scoped=True, tenant_column="tenant_id",
                       row_cap=2, timeout_ms=1000)
    injection = "x' OR true; DROP TABLE orders; --"
    sql, bound = query.bind({"label": injection}, "tenant-a")
    assert injection not in sql
    assert bound == {"label": injection, "__tenant_id": "tenant-a", "__row_cap": 3}
    assert 'WHERE "tenant_id" = %(__tenant_id)s LIMIT %(__row_cap)s' in sql
    for invalid in ({"label": injection, "__tenant_id": "tenant-b"}, {"label": 1}, {"sql": "SELECT 1"}, {}):
        with pytest.raises(ValueError):
            query.bind(invalid, "tenant-a")


def principal(**changes):
    return Principal(client_id="client-a", tenant_id="tenant-a", subject_id="staff-a",
                     kind=PrincipalKind.USER, scopes=frozenset()).model_copy(update=changes)


class NeverResolve:
    async def resolve(self, ref):
        raise AssertionError("a refused scope must not resolve credentials")

class NeverConnect:
    async def connect(self, *args, **kwargs):
        raise AssertionError("a refused scope must not contact a database")


def test_sql_helper_binds_scope_and_destination():
    destination = SqlDestination(host="db.example.com", port=5432, database="customer", schema="orders")
    binding = SqlBinding("client-a", "tenant-a", "staff-a", SecretRef(secret="db"), "v1", destination)
    calls = []
    async def denied(*args):
        calls.append(args)
        return False
    helper = SqlHelper(binding=binding, secrets=NeverResolve(), driver=NeverConnect(),
                       authorize_metadata=denied, authorize_rows=denied)
    for change in ({"client_id": "other"}, {"tenant_id": "other"}, {"subject_id": "other"}):
        result = run_async(helper.read(principal(**change), "orders", {}))
        assert not result.ok and result.error == "scope_refused"
    assert calls == []
    result = run_async(helper.read(principal(), "orders", {}))
    assert not result.ok and result.error == "rows_not_approved"
    assert calls == [(principal(), binding, "orders")]


@dataclass(repr=False)
class DatabaseCase:
    admin: object = field(repr=False)
    role: str
    credential: Secret = field(repr=False)
    binding: SqlBinding

    def grant(self, privilege):
        self.admin.execute(pgsql.SQL("GRANT {} ON {}.orders TO {}").format(
            pgsql.SQL(privilege), pgsql.Identifier(self.binding.destination.schema), pgsql.Identifier(self.role)))


@pytest.fixture
def sql_database(pg_schema):
    # Unique synthetic login; grant/drop only this fixture's tables and role.
    role = "sqlkit_" + uuid4().hex
    password = uuid4().hex + 'q"\\ tail'
    destination = SqlDestination(host=pg_schema.url.host, port=pg_schema.url.port,
                                 database=pg_schema.url.database, schema=pg_schema.name)
    connect = pg_schema.url.translate_connect_args(username="user", database="dbname")
    with psycopg.connect(**connect, autocommit=True) as admin:
        admin.execute(pgsql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS").format(
            pgsql.Identifier(role), pgsql.Literal(password)))
        try:
            admin.execute(pgsql.SQL("CREATE TABLE {}.orders (tenant_id text, total integer, label text)").format(pgsql.Identifier(pg_schema.name)))
            admin.execute(pgsql.SQL("INSERT INTO {}.orders VALUES ('tenant-a',10,'one'),('tenant-a',20,'two'),('tenant-a',30,'three'),('tenant-b',900,'victim')").format(pgsql.Identifier(pg_schema.name)))
            admin.execute(pgsql.SQL("CREATE TABLE {}._agentogami_write_probe_ (x integer)").format(pgsql.Identifier(pg_schema.name)))
            admin.execute(pgsql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(pgsql.Identifier(pg_schema.name), pgsql.Identifier(role)))
            admin.execute(pgsql.SQL("GRANT SELECT ON {}.orders, {}._agentogami_write_probe_ TO {}").format(
                pgsql.Identifier(pg_schema.name), pgsql.Identifier(pg_schema.name), pgsql.Identifier(role)))
            yield DatabaseCase(admin, role, Secret(json.dumps({"user": role, "password": password})),
                               SqlBinding("client-a", "tenant-a", "staff-a", SecretRef(secret="db"), "v1", destination))
        finally:
            admin.execute(pgsql.SQL("DROP TABLE {}.orders, {}._agentogami_write_probe_").format(pgsql.Identifier(pg_schema.name), pgsql.Identifier(pg_schema.name)))
            admin.execute(pgsql.SQL("REVOKE ALL ON SCHEMA {} FROM {}").format(pgsql.Identifier(pg_schema.name), pgsql.Identifier(role)))
            admin.execute(pgsql.SQL("DROP ROLE {}").format(pgsql.Identifier(role)))


@pytest.mark.postgres
def test_sql_fixture_grants_only_owned_tables_and_preserves_neighbor_schema(pg_schema):
    protected = "sql_fixture_protected_" + uuid4().hex
    neighbor_role = "sql_neighbor_" + uuid4().hex
    connect = pg_schema.url.translate_connect_args(username="user", database="dbname")
    case = None
    with isolated_schema(pg_schema.url) as neighbor, psycopg.connect(**connect, autocommit=True) as admin:
        own = pgsql.Identifier(pg_schema.name)
        other = pgsql.Identifier(neighbor.name)
        protected_id = pgsql.Identifier(protected)
        reader = pgsql.Identifier(neighbor_role)
        admin.execute(pgsql.SQL("CREATE ROLE {} NOLOGIN").format(reader))
        try:
            # A prior test may already have kernel tables in the session schema.
            admin.execute(pgsql.SQL("CREATE TABLE {}.{} (value text)").format(own, protected_id))
            admin.execute(pgsql.SQL("INSERT INTO {}.{} VALUES ('protected')").format(own, protected_id))
            admin.execute(pgsql.SQL("CREATE TABLE {}.orders (value text)").format(other))
            admin.execute(pgsql.SQL("INSERT INTO {}.orders VALUES ('neighbor')").format(other))
            admin.execute(pgsql.SQL("GRANT USAGE ON SCHEMA {}, {} TO {}").format(own, other, reader))
            admin.execute(pgsql.SQL("GRANT SELECT ON {}.{}, {}.orders TO {}").format(
                own, protected_id, other, reader))

            def snapshot(schema, table):
                identity = admin.execute("SELECT oid, relacl::text FROM pg_class WHERE oid=to_regclass(%s)",
                    (schema + '.' + table,)).fetchone()
                rows = admin.execute(pgsql.SQL("SELECT * FROM {}.{}").format(
                    pgsql.Identifier(schema), pgsql.Identifier(table))).fetchall()
                return identity, rows

            before = snapshot(pg_schema.name, protected), snapshot(neighbor.name, 'orders')
            role_before = admin.execute("SELECT oid FROM pg_roles WHERE rolname=%s", (neighbor_role,)).fetchone()
            # Drive the actual fixture through teardown, rather than duplicating
            # its GRANT/DROP statements or replacing the database with a fake.
            with contextmanager(sql_database.__wrapped__)(pg_schema) as case:
                for schema, table in ((pg_schema.name, protected), (neighbor.name, 'orders')):
                    assert not admin.execute("SELECT has_table_privilege(%s, %s, 'SELECT')",
                        (case.role, schema + '.' + table)).fetchone()[0], 'fixture login can read a non-owned table'
                for table in ('orders', '_agentogami_write_probe_'):
                    assert admin.execute("SELECT has_table_privilege(%s, %s, 'SELECT')",
                        (case.role, pg_schema.name + '.' + table)).fetchone()[0]
            assert admin.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (case.role,)).fetchone() is None
            for table in ('orders', '_agentogami_write_probe_'):
                assert admin.execute("SELECT to_regclass(%s)", (pg_schema.name + '.' + table,)).fetchone()==(None,)
            assert (snapshot(pg_schema.name, protected), snapshot(neighbor.name, 'orders'))==before
            assert admin.execute("SELECT oid FROM pg_roles WHERE rolname=%s", (neighbor_role,)).fetchone()==role_before
        finally:
            # Exact objects created above only. On a red run, dropping our own
            # sentinel also removes the erroneous grant so our fixture role can
            # be removed without revoking privileges on any pre-existing table.
            admin.execute(pgsql.SQL("DROP TABLE IF EXISTS {}.{}").format(own, protected_id))
            admin.execute(pgsql.SQL("DROP TABLE IF EXISTS {}.orders").format(other))
            admin.execute(pgsql.SQL("REVOKE ALL ON SCHEMA {}, {} FROM {}").format(own, other, reader))
            admin.execute(pgsql.SQL("DROP ROLE {}").format(reader))
            if case is not None:
                admin.execute(pgsql.SQL("DROP ROLE IF EXISTS {}").format(pgsql.Identifier(case.role)))


class FixedSecrets:
    def __init__(self, value):
        self.value = value
        self.refs = []

    async def resolve(self, ref):
        self.refs.append(ref)
        return self.value


async def allowed(*args):
    return True


def helper_for(case, **overrides):
    options = dict(binding=case.binding, secrets=FixedSecrets(case.credential),
                   driver=PostgresDriver(dev=True), authorize_metadata=allowed, authorize_rows=allowed)
    options.update(overrides)
    return SqlHelper(**options)


@pytest.mark.postgres
@pytest.mark.parametrize("privilege", ["INSERT", "UPDATE", "DELETE", "UPDATE(total)"])
def test_sql_read_connector_rejects_writable_credential(sql_database, privilege):
    sql_database.grant(privilege)
    result = run_async(helper_for(sql_database).probe(principal()))
    assert not result.ok and result.error == "credential_not_readonly"


@pytest.mark.postgres
def test_a_read_finds_a_table_only_by_its_schema_qualified_name(sql_database):
    """P96: the read session is pinned to search_path=pg_catalog (postgres.py `_session`), so a bare table name does not resolve and
    the kept query must name the connection's schema (`acme.orders`). Designer-facing refusals therefore never ask for a bare name."""
    schema = sql_database.binding.destination.schema
    qualified = NamedQuery("p96_qualified", f"SELECT tenant_id, total FROM {schema}.orders", {}, False, None, 10, 2000)
    bare = NamedQuery("p96_bare", "SELECT tenant_id, total FROM orders", {}, False, None, 10, 2000)
    found = run_async(helper_for(sql_database, queries=(qualified,)).read(principal(), "p96_qualified", {}))
    assert found.ok and len(found.rows) == 4
    missing = run_async(helper_for(sql_database, queries=(bare,)).read(principal(), "p96_bare", {}))
    # review 1 (1): the server rejected the statement (undefined table, SQLSTATE 42P01): the statement's own failure, named by
    # its SQLSTATE, no longer the catch-all `database_unavailable`, so the agent can correct its SQL
    assert not missing.ok and (missing.error, missing.sqlstate) == ("sql_statement_failed", "42P01")


@pytest.mark.postgres
def test_readonly_probe_refuses_writable_without_create(sql_database, monkeypatch):
    statements = []
    execute = psycopg.AsyncConnection.execute
    async def recording(conn, statement, *args, **kwargs):
        statements.append(str(statement))
        return await execute(conn, statement, *args, **kwargs)
    monkeypatch.setattr(psycopg.AsyncConnection, "execute", recording)
    helper = helper_for(sql_database)
    result = run_async(helper.probe(principal()))
    assert result.ok, result.error
    assert statements[0] == "SET TRANSACTION READ ONLY"
    assert not any(s.lstrip().split()[0].upper() in {"CREATE", "INSERT", "UPDATE", "DELETE", "DROP"} for s in statements)
    # A collision with the legacy probe name neither causes a false pass nor is touched.
    assert sql_database.admin.execute(pgsql.SQL("SELECT count(*) FROM {}._agentogami_write_probe_").format(
        pgsql.Identifier(sql_database.binding.destination.schema))).fetchone() == (0,)
    sql_database.grant("UPDATE")
    assert run_async(helper.probe(principal())).error == "credential_not_readonly"


@pytest.mark.postgres
def test_sql_postgres_enforces_principal_tenant_cap_and_transaction(sql_database):
    schema = sql_database.binding.destination.schema
    query = NamedQuery(name="orders", sql=f"SELECT tenant_id, total, label, current_setting('transaction_read_only') AS readonly, current_setting('statement_timeout') AS timeout FROM {schema}.orders ORDER BY total",
                       parameters={}, tenant_scoped=True, tenant_column="tenant_id", row_cap=2, timeout_ms=1000)
    helper = helper_for(sql_database, queries=(query,))
    result = run_async(helper.read(principal(), "orders", {}))
    assert result.ok, result.error
    assert result.untrusted and result.capped
    assert result.columns == ("tenant_id", "total", "label", "readonly", "timeout")
    assert result.rows == ({"tenant_id": "tenant-a", "total": 10, "label": "one", "readonly": "on", "timeout": "1s"},
                           {"tenant_id": "tenant-a", "total": 20, "label": "two", "readonly": "on", "timeout": "1s"})
    assert run_async(helper.read(principal(), "orders", {"__tenant_id": "tenant-b"})).error == "parameters_refused"
    assert run_async(helper.read(principal(), "SELECT * FROM orders", {})).error == "query_not_declared"


@pytest.mark.postgres
def test_sql_postgres_statement_timeout_closes_connection(sql_database, monkeypatch):
    query = NamedQuery(name="slow", sql="SELECT pg_catalog.pg_sleep(2)", parameters={},
                       tenant_scoped=False, tenant_column=None, row_cap=1, timeout_ms=100)
    owned = []
    execute = psycopg.AsyncConnection.execute
    async def capture(conn, *args, **kwargs):
        if conn.info.user == sql_database.role and not owned:
            owned.append((conn, asyncio.current_task()))
        return await execute(conn, *args, **kwargs)
    monkeypatch.setattr(psycopg.AsyncConnection, "execute", capture)

    async def scenario():
        result = await helper_for(sql_database, queries=(query,)).read(principal(), "slow", {})
        assert not result.ok and result.error == "query_cancelled"
        assert owned and all(conn.closed and task.done() for conn, task in owned), "client socket/task must end before helper return"
        # The total deadline starts before connect/catalog, so it can precede
        # PostgreSQL's per-statement timer. Observe asynchronous server teardown
        # separately; this wait neither retains custody nor extends driver I/O.
        deadline = asyncio.get_running_loop().time() + 1
        while sql_database.admin.execute("SELECT count(*) FROM pg_stat_activity WHERE usename=%s", (sql_database.role,)).fetchone() != (0,):
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(.01)
        assert sql_database.admin.execute("SELECT count(*) FROM pg_stat_activity WHERE usename=%s", (sql_database.role,)).fetchone() == (0,)

    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("encoding", ["literal", "json", "url", "key"])
def test_sql_results_never_expose_resolved_credential(sql_database, encoding):
    password = json.loads(sql_database.credential.reveal())["password"]
    value = password
    if encoding == "json":
        value = json.dumps({"nested": password})
    elif encoding == "url":
        value = quote(quote(password, safe=""), safe="")
    elif encoding == "key":
        value = json.dumps({password: "untrusted"})
    schema = sql_database.binding.destination.schema
    sql_database.admin.execute(pgsql.SQL("UPDATE {}.orders SET label=%s WHERE total=10").format(pgsql.Identifier(schema)), (value,))
    query = NamedQuery(name="echo", sql=f"SELECT tenant_id,label FROM {schema}.orders WHERE total=10",
                       parameters={}, tenant_scoped=True, tenant_column="tenant_id", row_cap=1, timeout_ms=1000)
    result = run_async(helper_for(sql_database, queries=(query,)).read(principal(), "echo", {}))
    if result.ok:
        pytest.fail("trusted helper returned a credential-bearing row")
    assert result.error == "result_credential_refused"
    assert result.rows == () and result.untrusted


def test_sql_named_registry_refuses_shadowed_reviewed_query():
    query = NamedQuery(name="orders", sql="SELECT 'tenant-a' AS tenant_id", parameters={},
                       tenant_scoped=True, tenant_column="tenant_id", row_cap=1, timeout_ms=1000)
    binding = SqlBinding("client-a", "tenant-a", "staff-a", SecretRef(secret="db"), "v1",
                         SqlDestination("db.example.com", 5432, "db", "data"))
    with pytest.raises(ValueError, match="duplicate"):
        SqlHelper(binding=binding, secrets=NeverResolve(), driver=NeverConnect(),
                  authorize_metadata=allowed, authorize_rows=allowed, queries=(query, query))


@pytest.mark.postgres
def test_sql_metadata_authority_never_authorizes_rows(sql_database):
    calls = []
    async def no_rows(*args):
        calls.append(args)
        return False
    helper = helper_for(sql_database, authorize_rows=no_rows)
    assert run_async(helper.probe(principal())).ok
    assert run_async(helper.read(principal(), "orders", {})).error == "rows_not_approved"
    assert calls == [(principal(), sql_database.binding, "orders")]
    async def no_metadata(*args):
        assert args == (principal(), sql_database.binding, "probe")
        return False
    helper = helper_for(sql_database, secrets=NeverResolve(), authorize_metadata=no_metadata)
    assert run_async(helper.probe(principal())).error == "metadata_not_approved"


@pytest.mark.postgres
def test_sql_probe_rechecks_rotated_credential_and_refuses_admin(sql_database):
    secrets = FixedSecrets(sql_database.credential)
    helper = helper_for(sql_database, secrets=secrets)
    assert run_async(helper.probe(principal())).ok
    # rotated to the test database's own admin login (the fixture's admin connection), whatever the server calls it; it was the
    # CI service's user and password written out, which another Postgres refuses as a failed login instead of an admin credential
    admin = sql_database.admin.info
    secrets.value = Secret(json.dumps({"user": admin.user, "password": admin.password}))
    assert run_async(helper.probe(principal())).error == "credential_not_readonly"
    assert secrets.refs == [SecretRef(secret="db"), SecretRef(secret="db")]


@pytest.mark.postgres
def test_sql_probe_refuses_set_role_and_security_definer_paths(sql_database):
    admin = sql_database.admin
    schema = pgsql.Identifier(sql_database.binding.destination.schema)
    extra = pgsql.Identifier("sqlkit_" + uuid4().hex)
    login = pgsql.Identifier(sql_database.role)
    admin.execute(pgsql.SQL("CREATE ROLE {} NOLOGIN").format(extra))
    try:
        admin.execute(pgsql.SQL("GRANT UPDATE ON {}.orders TO {}").format(schema, extra))
        admin.execute(pgsql.SQL("ALTER ROLE {} NOINHERIT").format(login))
        admin.execute(pgsql.SQL("GRANT {} TO {}").format(extra, login))
        assert run_async(helper_for(sql_database).probe(principal())).error == "credential_not_readonly"
    finally:
        admin.execute(pgsql.SQL("REVOKE {} FROM {}").format(extra, login))
        admin.execute(pgsql.SQL("REVOKE ALL ON {}.orders FROM {}").format(schema, extra))
        admin.execute(pgsql.SQL("DROP ROLE {}").format(extra))
    # One implicit transaction, executable by the fixture's login only: a PUBLIC-executable SECURITY DEFINER routine in the shared
    # test database makes every concurrent test world refuse itself (world_privileges_widened; its check is database-wide).
    admin.execute(pgsql.SQL("CREATE FUNCTION {s}.unsafe_write() RETURNS void LANGUAGE SQL SECURITY DEFINER AS 'UPDATE {s}.orders SET total=0'; "
        "REVOKE EXECUTE ON FUNCTION {s}.unsafe_write() FROM PUBLIC; GRANT EXECUTE ON FUNCTION {s}.unsafe_write() TO {r}").format(s=schema, r=login))
    try:
        assert run_async(helper_for(sql_database).probe(principal())).error == "credential_not_readonly"
    finally:
        admin.execute(pgsql.SQL("DROP FUNCTION {}.unsafe_write()").format(schema))


@pytest.mark.postgres
@pytest.mark.parametrize("power", ["pg_read_server_files", "pg_read_all_data"])
@pytest.mark.parametrize("through", ["granted", "set_role"])
def test_sql_probe_refuses_a_login_that_reads_server_files_or_every_table(sql_database, power, through):
    """(6), amended after review 1 (7): for a free-SQL login (`strict_grants`), a login that can read the server's files
    (pg_read_file, COPY FROM a file) or every table of every schema reads past the grants the client made table by table: the
    strict probe refuses it, also through a role it could SET ROLE to. The ordinary probe (a named-query login) still passes,
    so no live named-query agent on such a login breaks."""
    admin = sql_database.admin
    login = pgsql.Identifier(sql_database.role)
    assert run_async(helper_for(sql_database, driver=PostgresDriver(dev=True, strict_grants=True)).probe(principal())).ok
    if through == "granted":
        holder = login
    else:
        holder = pgsql.Identifier("sqlkit_" + uuid4().hex)
        admin.execute(pgsql.SQL("CREATE ROLE {} NOLOGIN").format(holder))
        admin.execute(pgsql.SQL("ALTER ROLE {} NOINHERIT").format(login))
        admin.execute(pgsql.SQL("GRANT {} TO {}").format(holder, login))
    admin.execute(pgsql.SQL("GRANT {} TO {}").format(pgsql.Identifier(power), holder))
    try:
        assert run_async(helper_for(sql_database).probe(principal())).ok
        strict = helper_for(sql_database, driver=PostgresDriver(dev=True, strict_grants=True))
        assert run_async(strict.probe(principal())).error == "credential_not_readonly"
    finally:
        admin.execute(pgsql.SQL("REVOKE {} FROM {}").format(pgsql.Identifier(power), holder))
        if holder is not login:
            admin.execute(pgsql.SQL("REVOKE {} FROM {}").format(holder, login))
            admin.execute(pgsql.SQL("DROP ROLE {}").format(holder))


@pytest.mark.parametrize("case", ["public", "mixed_private", "ambient_service", "credential_destination", "mysql"])
def test_sql_driver_enforces_checked_destination_without_network(case, monkeypatch):
    # Offline connection-factory boundary proof; this does not simulate MySQL support.
    destination = SqlDestination("db.example.com", 5432, "customer", "data", driver="mysql" if case == "mysql" else "postgresql")
    binding = SqlBinding("client-a", "tenant-a", "staff-a", SecretRef(secret="db"), "v1", destination)
    raw = {"user": "reader", "password": "synthetic-only-password"}
    if case == "credential_destination":
        raw["host"] = "other.example.com"
    sent, roots = [], []
    async def connect(**kwargs):
        sent.append({key: kwargs[key] for key in ("host", "hostaddr", "port", "dbname", "sslmode", "options")})
        roots.append(kwargs.get("sslrootcert"))
        raise RuntimeError("backend error must never be copied into a result")
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", connect)
    answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 5432))]
    if case == "mixed_private":
        answers.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 5432)))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: answers)
    if case == "ambient_service":
        monkeypatch.setenv("PGSERVICE", "unapproved-service")
    helper = SqlHelper(binding=binding, secrets=FixedSecrets(Secret(json.dumps(raw))), driver=PostgresDriver(),
                       authorize_metadata=allowed, authorize_rows=allowed)
    result = run_async(helper.probe(principal()))
    assert not result.ok and result.rows == ()
    assert len(sent) == (1 if case == "public" else 0)
    if sent:
        assert sent == [{"host": "db.example.com", "hostaddr": "8.8.8.8", "port": 5432,
                         "dbname": "customer", "sslmode": "verify-full", "options": "-csearch_path=pg_catalog"}]
        # G2: verify-full against the system trust store, never libpq's absent ~/.postgresql/root.crt
        assert roots == [trust_store()] and (roots[0] == "system" or os.path.isfile(roots[0]))
    # A private address among the answers is named as such (WebAddressRefused, by class), not database_unavailable
    assert result.error == {"ambient_service": "ambient_service_refused", "credential_destination": "credential_invalid",
                            "mysql": "driver_unavailable", "mixed_private": "database_address_not_public"}.get(
                                case, "database_unavailable")


@pytest.mark.postgres
def test_sql_real_login_numeric_password_cannot_escape_as_integer(sql_database):
    sql_database.admin.execute(pgsql.SQL("ALTER ROLE {} PASSWORD {}").format(
        pgsql.Identifier(sql_database.role), pgsql.Literal("10")))
    credential = Secret(json.dumps({"user": sql_database.role, "password": "10"}))
    query = NamedQuery(name="numeric_echo", sql=f"SELECT tenant_id,total FROM {sql_database.binding.destination.schema}.orders WHERE total=10",
                       parameters={}, tenant_scoped=True, tenant_column="tenant_id", row_cap=1, timeout_ms=1000)
    helper = helper_for(sql_database, secrets=FixedSecrets(credential), queries=(query,))
    assert run_async(helper.probe(principal())).ok, "the actual read-only LOGIN must authenticate"
    result = run_async(helper.read(principal(), query.name, {}))
    assert not result.ok, "an integer equivalent to the resolved password must not cross the helper boundary"
    assert result.error == "result_credential_refused" and result.rows == result.columns == ()


@pytest.mark.parametrize("value,password", [
    (10, "10"), (True, "true"), (False, "false"), (None, "null"), (12.5, "12.5"),
    (Decimal("42.00"), "42.00"), (date(2026, 1, 2), "2026-01-02"),
    (datetime(2026, 1, 2, 3, 4, 5), "2026-01-02T03:04:05"),
    (time(3, 4, 5), "03:04:05"),
    (UUID("12345678-1234-5678-1234-567812345678"), "12345678-1234-5678-1234-567812345678"),
])
def test_sql_scalar_wire_representations_refuse_credential_equivalents(value, password):
    credential = Secret(json.dumps({"user": "synthetic_reader", "password": password}))
    result = SqlResult(True, rows=({"value": value},), columns=("value",))
    with pytest.raises(SqlRefused, match="^result_credential_refused$"):
        safe_result(result, credential)


def test_sql_result_of_a_user_without_a_password_is_not_refused_as_a_credential():
    # An empty password is in every string: it is no secret to look for. The user name still is.
    credential = Secret(json.dumps({"user": "synthetic_reader", "password": ""}))
    result = safe_result(SqlResult(True, rows=({"note": "ready", "total": 10},), columns=("note", "total")), credential)
    assert result.ok and result.rows == ({"note": "ready", "total": 10},)
    with pytest.raises(SqlRefused, match="^result_credential_refused$"):
        safe_result(SqlResult(True, rows=({"who": "synthetic_reader"},), columns=("who",)), credential)


@pytest.mark.parametrize("raw,dialled", [
    ({"user": "reader", "password": ""}, [("", "reader")]),
    ({"user": "", "password": "synthetic-only-password"}, []),
])
def test_sql_postgres_login_needs_a_user_name_but_not_a_password(raw, dialled, monkeypatch):
    # Offline connection-factory boundary: what reaches libpq. `password=''` is passed as set, so libpq reads no ambient one.
    destination = SqlDestination("db.example.com", 5432, "customer", "data")
    binding = SqlBinding("client-a", "tenant-a", "staff-a", SecretRef(secret="db"), "v1", destination)
    sent = []
    async def connect(**kwargs):
        sent.append((kwargs["password"], kwargs["user"]))
        raise RuntimeError("no database here")
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 5432))])
    helper = SqlHelper(binding=binding, secrets=FixedSecrets(Secret(json.dumps(raw))), driver=PostgresDriver(),
                       authorize_metadata=allowed, authorize_rows=allowed)
    result = run_async(helper.probe(principal()))
    assert result.error == ("database_unavailable" if dialled else "credential_invalid")
    assert sent[:1] == dialled


def test_sql_scalar_scan_preserves_supported_wire_types_and_bounds():
    values = (10, True, False, None, 12.5, Decimal("42.00"), date(2026, 1, 2),
              datetime(2026, 1, 2, 3, 4, 5), time(3, 4, 5),
              UUID("12345678-1234-5678-1234-567812345678"))
    credential = Secret(json.dumps({"user": "synthetic_reader", "password": "unrelated-synthetic-password"}))
    result = safe_result(SqlResult(True, rows=values, capped=True), credential)
    assert result.ok and result.untrusted and result.capped
    assert result.rows == (10, True, False, None, 12.5, "42.00", "2026-01-02",
                           "2026-01-02T03:04:05", "03:04:05", "12345678-1234-5678-1234-567812345678")
    assert tuple(type(value) for value in result.rows[:5]) == (int, bool, bool, type(None), float)
    for unsupported in (float("inf"), object()):
        with pytest.raises(SqlRefused, match="^result_type_refused$"):
            safe_result(SqlResult(True, rows=(unsupported,)), credential)
    with pytest.raises(SqlRefused, match="^result_bounds_exceeded$"):
        safe_result(SqlResult(True, rows=("x" * 1_000_001,)), credential)


@pytest.mark.parametrize("method", ["probe", "read"])
@pytest.mark.parametrize("boundary", ["authority", "resolver"])
@pytest.mark.parametrize("failure", ["arbitrary_refusal", "fixed_refusal", "ordinary"])
def test_sql_external_callback_failures_have_only_trusted_diagnostics(method, boundary, failure):
    calls, connected = [], []
    marker = "synthetic-external-diagnostic-must-not-escape"
    def refuse():
        if failure == "ordinary":
            raise RuntimeError(marker)
        raise SqlRefused(marker if failure == "arbitrary_refusal" else "credential_not_readonly")
    async def authorize(*args):
        calls.append("authority")
        if boundary == "authority":
            refuse()
        return True
    class Secrets:
        async def resolve(self, ref):
            calls.append("resolver")
            refuse()
    class Driver:
        async def probe(self, *args):
            connected.append(True)
        async def read(self, *args):
            connected.append(True)
    binding = SqlBinding("client-a", "tenant-a", "staff-a", SecretRef(secret="db"), "v1",
                         SqlDestination("db.example.com", 5432, "db", "data"))
    query = NamedQuery("fixed", "SELECT 1", {}, False, None, 1, 1000)
    helper = SqlHelper(binding=binding, secrets=Secrets(), driver=Driver(),
                       authorize_metadata=authorize, authorize_rows=authorize, queries=(query,))
    result = run_async(helper.probe(principal()) if method == "probe" else helper.read(principal(), "fixed", {}))
    assert result.error == "database_unavailable" and not result.ok
    assert result.rows == result.columns == () and marker not in repr(result)
    assert calls == (["authority"] if boundary == "authority" else ["authority", "resolver"])
    assert connected == [], "callback failures must stop before driver use"


@pytest.mark.parametrize("method", ["probe", "read"])
@pytest.mark.parametrize("code,expected", [("query_cancelled", "query_cancelled"),
                                          ("synthetic-driver-diagnostic-must-not-escape", "database_unavailable")])
def test_sql_driver_refusals_keep_fixed_classifications_only(method, code, expected):
    class Driver:
        async def probe(self, *args):
            raise SqlRefused(code)
        async def read(self, *args):
            raise SqlRefused(code)
    binding = SqlBinding("client-a", "tenant-a", "staff-a", SecretRef(secret="db"), "v1",
                         SqlDestination("db.example.com", 5432, "db", "data"))
    query = NamedQuery("fixed", "SELECT 1", {}, False, None, 1, 1000)
    helper = SqlHelper(binding=binding, secrets=FixedSecrets(Secret(json.dumps({"user": "reader", "password": "synthetic-password"}))),
                       driver=Driver(), authorize_metadata=allowed, authorize_rows=allowed, queries=(query,))
    result = run_async(helper.probe(principal()) if method == "probe" else helper.read(principal(), "fixed", {}))
    assert not result.ok and result.error == expected and result.rows == ()


def test_postgres_tls_names_the_system_trust_store_or_refuses(monkeypatch):
    """G2: verify-full needs root certificates; with no file and a libpq without `system` there is no session at all,
    never a weaker sslmode."""
    import ssl
    from agentogami.adapters.sql import SqlRefused
    from agentogami.adapters.sql import postgres
    found = trust_store()
    assert found == "system" or os.path.isfile(found)
    Paths = type(ssl.get_default_verify_paths())
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: Paths(None, None, "SSL_CERT_FILE", "/nonexistent/cert.pem",
                                                                     "SSL_CERT_DIR", "/nonexistent/certs"))
    assert trust_store() == "system", "libpq >= 16 (the pinned psycopg-binary) has its own system store"
    monkeypatch.setattr(postgres.psycopg.pq, "version", lambda: 150000)
    with pytest.raises(SqlRefused) as refused:
        trust_store()
    assert refused.value.args[0] == "driver_unavailable"



@pytest.mark.postgres
def test_a_real_server_refusing_the_password_or_the_database_names_the_stage(sql_database):
    """against a real PostgreSQL (dev mode, no TLS, as the driver dials loopback): the stage diagnosis speaks the server's
    own password exchange (SCRAM-SHA-256 here), so a wrong password is the login and a missing database is the database,
    each by its SQLSTATE; the right login on the right database still probes ok."""
    from dataclasses import replace
    wrong = Secret(json.dumps({"user": sql_database.role, "password": "not-" + uuid4().hex}))
    refused = run_async(helper_for(sql_database, secrets=FixedSecrets(wrong)).probe(principal()))
    assert refused == SqlResult(False, "database_login_failed")
    missing = replace(sql_database.binding, destination=replace(sql_database.binding.destination,
                                                                database="d603_missing_" + uuid4().hex[:8]))
    absent = run_async(helper_for(sql_database, binding=missing).probe(principal()))
    assert absent == SqlResult(False, "database_not_found")
    assert run_async(helper_for(sql_database).probe(principal())).ok
