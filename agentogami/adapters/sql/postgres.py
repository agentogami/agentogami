"""Trusted psycopg3 PostgreSQL driver (04.07; design4.4/8.1/12.7).

No write/CREATE probe. Every fresh session checks the actual authenticated role,
including reachable roles, column grants, ownership and SECURITY DEFINER routines.
A successful probe is not cached authority. Fixed reviewed SQL and READ ONLY
transactions remain mandatory; catalog inspection is conservative, not a SQL parser.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import time
from contextlib import AsyncExitStack, asynccontextmanager

import psycopg

from agentogami.adapters.http.web import WebAddressRefused, WebAddressUnresolved, _resolved_http_connect_ips
from agentogami.contracts import Secret
from . import SqlRefused, SqlResult, _SQL_DEADLINE

# NET-NEW probe policy reuses Hermes's connector 30s request budget. One
# monotonic budget includes DNS, connect, catalog/query/fetch and cleanup.
_PROBE_TIMEOUT_MS = 30_000
# What the login reads in one schema: the tables (what a layout read lists) and every relation it may select from.
_VISIBLE = """SELECT pg_catalog.count(*) FILTER (WHERE c.relkind IN ('r','p')), pg_catalog.count(*)
 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname=%s AND c.relkind IN ('r','p','v','m','f')
 AND (pg_catalog.has_table_privilege(current_user,c.oid,'SELECT')
 OR pg_catalog.has_any_column_privilege(current_user,c.oid,'SELECT'))"""

# The credential must lack persistent write privileges in this database, also
# through a role it could SET ROLE to (MEMBER, not only currently inherited USAGE).
# PUBLIC temporary-table permission is not a persistent write grant; generated
# SQL is never accepted and every actual query remains READ ONLY on a fresh session.
_READONLY = """
WITH reachable AS (
 SELECT r.* FROM pg_catalog.pg_roles r
 WHERE pg_catalog.pg_has_role(session_user, r.oid, 'MEMBER')
)
SELECT NOT (
 EXISTS (SELECT 1 FROM reachable WHERE rolsuper OR rolcreatedb OR rolcreaterole
   OR rolreplication OR rolbypassrls OR rolname IN ('pg_write_server_files','pg_execute_server_program'))
 OR EXISTS (SELECT 1 FROM reachable r, pg_catalog.pg_database d
   WHERE d.datname = current_database() AND
    (d.datdba = r.oid OR pg_catalog.has_database_privilege(r.oid,d.oid,'CREATE')))
 OR EXISTS (SELECT 1 FROM reachable r, pg_catalog.pg_namespace n
   WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND
    (n.nspowner = r.oid OR pg_catalog.has_schema_privilege(r.oid,n.oid,'CREATE')))
 OR EXISTS (SELECT 1 FROM reachable r, pg_catalog.pg_class c
   JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
   WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
   AND c.relkind IN ('r','p','v','m','f') AND
    (c.relowner=r.oid OR pg_catalog.has_table_privilege(r.oid,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
     OR pg_catalog.has_any_column_privilege(r.oid,c.oid,'INSERT,UPDATE,REFERENCES')))
 OR EXISTS (SELECT 1 FROM reachable r, pg_catalog.pg_class c
   WHERE c.relkind='S' AND
    (c.relowner=r.oid OR pg_catalog.has_sequence_privilege(r.oid,c.oid,'USAGE,UPDATE')))
 OR EXISTS (SELECT 1 FROM reachable r, pg_catalog.pg_proc p
   JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
   WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND
    (p.proowner=r.oid OR (p.prosecdef AND pg_catalog.has_function_privilege(r.oid,p.oid,'EXECUTE'))))
 OR EXISTS (SELECT 1 FROM reachable r, pg_catalog.pg_largeobject_metadata l
   WHERE l.lomowner=r.oid OR EXISTS (
    SELECT 1 FROM pg_catalog.aclexplode(l.lomacl) a
    WHERE a.privilege_type='UPDATE' AND a.grantee IN (0,r.oid)))
)
"""

# (6), amended by the coordinator after review 1 (7): a free-SQL login may not read the server's files or every table
# (pg_read_server_files, pg_read_all_data), also through a role it could SET ROLE to: the client's table-by-table grants stay
# a guard under governed free SQL. Checked for free-SQL sessions only (`strict_grants`): when the access is proposed, at Go
# live (the served agent's test of that login) and at each free read; a named-query login is judged as before.
_GRANTS_ONLY = """
SELECT NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles r
 WHERE pg_catalog.pg_has_role(session_user, r.oid, 'MEMBER')
 AND r.rolname IN ('pg_read_server_files','pg_read_all_data'))
"""


class _UnpooledConnection(psycopg.AsyncConnection):
    """Own waiter teardown and close together, without SQL cancellation traffic."""

    async def wait(self, gen, interval=0.1, timeout=None):
        # Public psycopg extension point and wait_async API. The pinned default
        # interval is 0.1s; preserve explicit interval/timeout and normal errors.
        try:
            return await psycopg.waiting.wait_async(gen, self.fileno(), interval=interval, timeout=timeout)
        except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
            # wait_async has now unregistered its own socket. Only then close,
            # so an old finally cannot remove a replacement socket's callbacks.
            # Direct/unpooled close has no suspension in pinned psycopg.
            await self.close()
            raise


def trust_store() -> str:
    """The root certificates `verify-full` checks the server against. libpq's own default is `~/.postgresql/root.crt`, which no
    host here has, so every TLS login failed ("root certificate file ... does not exist"; G2). Name the system trust store:
    the file this Python's OpenSSL uses (`ssl.get_default_verify_paths`, which honours SSL_CERT_FILE), else libpq's
    `system` (libpq >= 16). The file comes first because psycopg-binary bundles its own OpenSSL, whose default store is not
    the system's: `system` failed verification in the release image once SSL_CERT_FILE was unset, the file did not
    (evidence: ~/agentogami-temp/claude-gates/stage5/golive-creds/pgtls). Never a weaker sslmode: no store, no session."""
    import ssl
    paths = ssl.get_default_verify_paths()
    for candidate in (paths.cafile, paths.openssl_cafile):
        if candidate and os.path.isfile(candidate):
            return candidate
    if psycopg.pq.version() >= 160000:
        return "system"
    raise SqlRefused("driver_unavailable")


async def _diagnosed(destination, address, port, raw, root) -> str | None:
    """The failed stage's code, inside what is left of the call's one deadline (`_SQL_DEADLINE`, which the bounded call
    also enforces by cancelling). `root` is the driver's own trust store; None in dev, which dials without TLS as the driver does."""
    import ssl
    from .pg_diagnosis import diagnose
    tls = None
    if root is not None:
        tls = ssl.create_default_context() if root == "system" else ssl.create_default_context(cafile=root)
    deadline = _SQL_DEADLINE.get()
    left = _PROBE_TIMEOUT_MS / 1000 if deadline is None else deadline - time.monotonic()
    if left <= 0:
        return None
    return await diagnose(host=destination.host, address=address, port=port, database=destination.database,
                          user=raw["user"], password=raw["password"], tls=tls, timeout_s=left)


class PostgresDriver:
    """One direct session per invocation; no retries, DSNs, service files or model code.

    Production dials one checked public numeric IP, preserving the approved hostname
    for verify-full TLS. Explicit dev mode permits loopback only for offline tests.
    An optional deployment-approved SSH client stays inside the same bounded call.
    """
    def __init__(self, *, dev=False, ssh_tunnel=None, strict_grants=False):
        if type(dev) is not bool or type(strict_grants) is not bool:
            raise ValueError("dev must be explicit")
        self.dev = dev
        self.ssh_tunnel = ssh_tunnel
        self.strict_grants = strict_grants   # Every session also refuses a login that reads past its grants

    @asynccontextmanager
    async def _session(self, destination, credential, timeout_ms, _ssh=None, strict=False):
        if destination.driver != "postgresql":
            raise SqlRefused("driver_unavailable")
        if not isinstance(credential, Secret):
            raise SqlRefused("credential_invalid")
        if "PGSERVICE" in os.environ or "PGSERVICEFILE" in os.environ:
            raise SqlRefused("ambient_service_refused")
        try:
            raw = json.loads(credential.reveal())
            # a database user may have no password (the value then holds an empty one), never no name
            if set(raw) != {"user", "password"} or any(type(raw[k]) is not str for k in raw) or not raw["user"]:
                raise ValueError
        except (ValueError, TypeError):
            raise SqlRefused("credential_invalid") from None
        stack = AsyncExitStack()
        try:
            if _ssh is not None:
                if self.ssh_tunnel is None:
                    raise SqlRefused("driver_unavailable")
                address, port = await stack.enter_async_context(self.ssh_tunnel.open(
                    _ssh[0], destination.port, _ssh[1]))
            else:
                try:
                    ip = ipaddress.ip_address(destination.host)
                except ValueError:
                    ip = None
                if self.dev and ip is not None and ip.is_loopback:
                    addresses = [destination.host]
                else:
                    # Checked numeric dial, original hostname for verify-full.
                    try:
                        addresses = await asyncio.to_thread(_resolved_http_connect_ips, destination.host, destination.port)
                    except WebAddressUnresolved:   # By class, before its parent
                        raise SqlRefused("database_name_unresolved") from None
                    except WebAddressRefused:
                        raise SqlRefused("database_address_not_public") from None
                address, port = addresses[0], destination.port
            tls = {"sslmode": "disable"} if self.dev else {"sslmode": "verify-full", "sslrootcert": trust_store()}
            try:
                conn = await _UnpooledConnection.connect(host=destination.host, hostaddr=address,
                    port=port, dbname=destination.database, user=raw["user"], password=raw["password"],
                    options="-csearch_path=pg_catalog", **tls,
                    connect_timeout=max(1, (timeout_ms + 999)//1000), passfile=os.devnull)
            except psycopg.errors.QueryCanceled:
                raise
            except psycopg.OperationalError:
                # Libpq's failed connection carries no SQLSTATE, only words; walk the stages again to the same checked
                # address and name the first that fails by structure (pg_diagnosis). Nothing it cannot name: the plain code.
                raise SqlRefused(await _diagnosed(destination, address, port, raw, None if self.dev else tls["sslrootcert"])
                                 or "database_unavailable") from None
            stack.push_async_callback(conn.close)
            await conn.execute("SET TRANSACTION READ ONLY")
            await conn.execute("SELECT pg_catalog.set_config('statement_timeout', %s, true)", (str(timeout_ms),))
            actual = await (await conn.execute("SELECT current_user, session_user, current_database()")).fetchone()
            if actual != (raw["user"], raw["user"], destination.database):
                raise SqlRefused("credential_identity_changed")
            if await (await conn.execute(_READONLY)).fetchone() != (True,):
                raise SqlRefused("credential_not_readonly")
            if (strict or self.strict_grants) and await (await conn.execute(_GRANTS_ONLY)).fetchone() != (True,):
                raise SqlRefused("credential_not_readonly")
            # By the catalog's row: a schema that does not exist is the same refusal, not an error of the check itself
            if await (await conn.execute("SELECT pg_catalog.has_schema_privilege(current_user, n.oid, 'USAGE') "
                    "FROM pg_catalog.pg_namespace n WHERE n.nspname=%s", (destination.schema,))).fetchone() != (True,):
                raise SqlRefused("credential_scope_unavailable")
            yield conn
        except psycopg.errors.QueryCanceled:
            raise SqlRefused("query_cancelled") from None
        finally:
            # Unpooled, single-use READ ONLY session: closing aborts its txn.
            # Never start a network rollback after the deadline or cancellation.
            await stack.aclose()  # DB closes before the exact SSH child is reaped

    async def _bounded(self, destination, credential, timeout_ms, operation, _ssh=None, strict=False):
        async def perform():
            # a subclass's own _session (the test world's) predates `strict`: it is passed only when it is asked for
            async with self._session(destination, credential, timeout_ms, _ssh, **({'strict': True} if strict else {})) as conn:
                return await operation(conn)

        async def stop():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        deadline = time.monotonic() + timeout_ms / 1000
        previous = _SQL_DEADLINE.get()
        if previous is not None:
            deadline = min(deadline, previous)
        token = _SQL_DEADLINE.set(deadline)
        try:
            task = asyncio.create_task(perform())
        finally:
            _SQL_DEADLINE.reset(token)
        try:
            # Unlike wait_for, wait never forwards caller cancellation outside
            # our supervised cleanup. Its timer is monotonic.
            done, _ = await asyncio.wait({task}, timeout=max(0, deadline - time.monotonic()))
            if not done:
                raise SqlRefused("query_cancelled")
            return task.result()
        finally:
            if not task.done():
                cleanup = asyncio.create_task(stop())
                cancelled = False
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        # Repeated parent cancellation cannot release custody
                        # while the owned task could still dial or execute.
                        cancelled = True
                cleanup.result()
                if cancelled:
                    raise asyncio.CancelledError
            elif not task.cancelled():
                # Retrieve a concurrent failure even if the parent was cancelled
                # just as the owned task ended; no unhandled backend diagnostics.
                task.exception()

    async def probe(self, destination, credential, *, _ssh=None):
        """Verify the session and return how many tables the login reads in the schema. A schema where it reads no
        relation at all is refused: there is nothing to ask there."""
        async def probe(conn):
            tables, relations = await (await conn.execute(_VISIBLE, (destination.schema,))).fetchone()
            if not relations:
                raise SqlRefused("database_schema_empty")
            return tables
        return await self._bounded(destination, credential, _PROBE_TIMEOUT_MS, probe, _ssh)

    async def read(self, destination, credential, query, statement, bound, *, _ssh=None):
        statement = _typed_optional(statement, query)
        async def read(conn):
            try:
                return await rows(conn)
            except psycopg.errors.QueryCanceled:
                raise
            except psycopg.Error as error:
                raise _statement_refusal(error) from None

        async def rows(conn):
            if free:
                cursor, columns = await _executed(conn, statement, bound)
                return await _bounded_page(cursor, columns, query)
            return await _page(conn, query, statement, bound)
        free = getattr(query, 'tables', None) is not None   # A free-SQL access (adapters/sql/free.py)
        return await self._bounded(destination, credential, query.timeout_ms, read, _ssh, strict=free)

    async def read_steps(self, destination, credential, steps, timeout_ms, *, _ssh=None):
        """Run `steps`, a plan of fixed statements, in ONE session (verified as every session is, READ ONLY): each yielded
        (query, statement, bound, recoverable) is sent and its SqlResult sent back; the plan's return value is the result.
        A recoverable statement has its own `query.timeout_ms` inside a savepoint: refused or cancelled, it comes back as a
        failed SqlResult and the session goes on."""
        async def run(conn):
            step = next(steps)
            while True:
                query, statement, bound, recoverable = step
                try:
                    if recoverable:
                        async with conn.transaction():   # a savepoint: the timeout and a failure end with it
                            await conn.execute("SELECT pg_catalog.set_config('statement_timeout', %s, true)",
                                               (str(query.timeout_ms),))
                            result = await _page(conn, query, statement, bound)
                    else:
                        result = await _page(conn, query, statement, bound)
                except psycopg.errors.QueryCanceled:
                    if not recoverable:
                        raise
                    result = SqlResult(False, "query_cancelled")
                except psycopg.Error as error:
                    if not recoverable:
                        raise _statement_refusal(error) from None
                    result = SqlResult(False, _statement_refusal(error).code)
                try:
                    step = steps.send(result)
                except StopIteration as done:
                    return done.value
        return await self._bounded(destination, credential, timeout_ms, run, _ssh)


async def _executed(conn, statement, bound):
    cursor = await conn.execute(statement, bound)
    columns = tuple(column.name for column in cursor.description)
    if len(set(columns)) != len(columns):
        raise SqlRefused("duplicate_columns")
    return cursor, columns


async def _page(conn, query, statement, bound):
    cursor, columns = await _executed(conn, statement, bound)
    # make_db_query_tool(L446-455), with changes: async psycopg, fixed SQL,
    # fetch cap+1 to distinguish truncation, principal predicate and RO txn.
    rows = await cursor.fetchmany(query.row_cap + 1)
    return SqlResult(True, rows=tuple(dict(zip(columns, row)) for row in rows[:query.row_cap]),
                     columns=columns, capped=len(rows) > query.row_cap)


# review 1 (1) and its follow-up: the database's own trouble, never the agent's SQL: connection class 08, insufficient
# resources (53), system I/O (58), internal errors (XX), and the server's shutdowns, start-up and recovery (57P01-57P05). A missing
# SELECT grant (42501) is the platform's set-up (the stored login), which the agent cannot fix. Every other SQLSTATE is the server
# rejecting the statement itself.
_DATABASE_CLASSES = ('08', '53', '58', 'XX')
_DATABASE_STATES = frozenset({'57P01', '57P02', '57P03', '57P04', '57P05'})
_GRANT_MISSING = '42501'


def _statement_refusal(error):
    """The fixed refusal of a psycopg error raised while the agent's statement ran, by its SQLSTATE (never by its words): the
    statement's own failure (`sql_statement_failed` with that SQLSTATE), or `database_unavailable` for a connection-class state or
    a driver error without one."""
    from . import _SQLSTATE
    state = getattr(error, 'sqlstate', None)
    if (not isinstance(state, str) or not _SQLSTATE.fullmatch(state) or state.startswith(_DATABASE_CLASSES)
            or state in _DATABASE_STATES):
        return SqlRefused('database_unavailable')
    if state == _GRANT_MISSING:
        return SqlRefused('credential_grant_missing')
    return SqlRefused('sql_statement_failed', sqlstate=state)


# PostgreSQL cannot type a NULL bind it only sees in `%(p)s IS NULL`; an optional parameter is cast to its declared type.
_PG_TYPES = {str: 'pg_catalog.text', int: 'pg_catalog.int8', float: 'pg_catalog.float8', bool: 'pg_catalog.bool'}


def _typed_optional(statement, query):
    """Each bind of an optional parameter as CAST(%(p)s AS <its declared type>): the exact bind token only (a `%` appears in a
    named query's SQL only as a bind, NamedQuery's own rule), so nothing else of the statement changes."""
    for name in sorted(getattr(query, 'optional', ()) or ()):
        statement = statement.replace(f'%({name})s', f'CAST(%({name})s AS {_PG_TYPES[query.parameters[name]]})')
    return statement


async def _bounded_page(cursor, columns, query):
    """review 1 (3): the page of a free-SQL read, as `free.bounded` shaped it. The server measured the page; over the
    budget it sent one row of counts and no data, so nothing larger ever reached this process."""
    from .free import BOUND_COLUMNS, RESULT_BYTES
    if columns[:len(BOUND_COLUMNS)] != BOUND_COLUMNS:
        raise SqlRefused("database_unavailable")
    rows = await cursor.fetchmany(query.row_cap + 2)
    if not rows or rows[0][1] > RESULT_BYTES:
        raise SqlRefused("result_bounds_exceeded")
    count, data = rows[0][0], columns[len(BOUND_COLUMNS):]
    found = [] if count == 0 else [row[len(BOUND_COLUMNS):] for row in rows]
    return SqlResult(True, rows=tuple(dict(zip(data, row)) for row in found[:query.row_cap]), columns=data,
                     capped=len(found) > query.row_cap)
