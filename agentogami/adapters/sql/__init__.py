"""Trusted SQL helper (04.07; spec04 connector kit).

NamedQuery declarations remain reviewed and fixed. The separate exploration entrypoint
accepts task SQL under explicit host row authority. Hosts bind the authenticated
Principal and separate metadata/row authority; model input never grants custody.
The helper is an adapter, not an approval issuer or a replacement for dispatch.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
import asyncio
import base64
import ipaddress
import math
import re
import struct
import time
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from agentogami.contracts import Principal, SecretRef

_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_BIND = re.compile(r"%\(([a-zA-Z_][a-zA-Z0-9_]*)\)s")
_SQL_DEADLINE = ContextVar("sql_total_deadline", default=None)
_ERROR_CODES = frozenset({
    "scope_refused", "rows_not_approved", "query_not_declared", "parameters_refused",
    "metadata_not_approved", "database_unavailable", "driver_unavailable", "sign_in_needed",
    "credential_invalid", "ambient_service_refused", "credential_identity_changed",
    "credential_not_readonly", "credential_scope_unavailable", "query_cancelled",
    "duplicate_columns", "result_bounds_exceeded", "result_credential_refused",
    "result_type_refused", "result_key_collision",
    "sql_statement_failed",   # review 1 (1): the server rejected the statement itself (its SQLSTATE in `sqlstate`)
    "credential_grant_missing",   # The stored login lacks SELECT on a table or column it reads (SQLSTATE 42501)
    "data_not_held", "read_not_supported", "read_failed",   # A self-test's read of its test data (TEST_READ_CODES)
    "not_found", "lookup_limited", "identifiers_limited",   # A lookup by one identifier: no one record of that value; too many tries
}) | frozenset(("database_name_unresolved", "database_address_not_public", "database_connection_refused",
                "database_connection_timed_out", "database_tls_not_offered", "database_tls_untrusted",
                "database_tls_name_mismatch", "database_login_failed", "database_not_found", "database_connect_denied",
                "database_access_refused", "database_schema_empty"))

# Why a self-test's own data did not answer a read, never the agent's doing: it holds no such table or column, the platform cannot run that
# SQL on it, or its database failed. The agent reads the code as its tool's error, so none of them says "test".
TEST_READ_CODES = ("data_not_held", "read_not_supported", "read_failed")

_SQLSTATE = re.compile(r"[0-9A-Z]{5}")   # review 1 (1): a SQLSTATE is five digits or upper-case letters

# The stage a connection failed at, as the driver names it by exception class, TLS verify code or
# SQLSTATE (postgres.py, pg_diagnosis.py), never by an error's words. One plain sentence each says what to fix, in the
# client's terms; none has a placeholder, so no user, password or connection string can enter it. A failure with no stage
# named stays `database_unavailable`, which has no sentence: nothing more is known.
CONNECTION_FAILURES = MappingProxyType({
    "database_name_unresolved": "The database address could not be found (no DNS record): check how the host name is spelled.",
    "database_address_not_public": "The database address points to a private or local network, which the platform cannot "
                                   "reach: it needs an address that is reachable from the internet.",
    "database_connection_refused": "The database server refused the connection: check the port, and that the server is "
                                   "running and accepts connections from outside.",
    "database_connection_timed_out": "The database server did not answer in time: check that a firewall lets connections to "
                                     "that host and port in from the internet.",
    "database_tls_not_offered": "The server answered but offers no encrypted (TLS/SSL) connection, which the platform requires: "
                                "whoever runs the database turns SSL on.",
    "database_tls_untrusted": "The server's TLS certificate is not signed by a trusted public authority (it may be "
                              "self-signed): the server needs a certificate from a public authority.",
    "database_tls_name_mismatch": "The server's TLS certificate is for another host name: enter the host name the "
                                  "certificate names, or give the server a certificate for this one.",
    "database_login_failed": "The server refused the login: check the user name and password, and enter them again on the "
                             "database card.",
    "database_access_refused": "The server does not let this user sign in to that database: check the database name and the "
                               "user name on the card. If both are right, whoever runs the database allows this login.",
    "database_not_found": "The login works, but the server has no database with that name: check the database name on the "
                          "card.",
    "database_connect_denied": "The login works, but this user may not connect to that database: whoever runs it grants the "
                               "user CONNECT on it.",
    "database_schema_empty": "The login works, but it sees no table in this schema: check the schema name. The login may not "
                             "be allowed to see the tables; whoever runs the database grants it.",
    "credential_scope_unavailable": "This login cannot read this schema: check the schema name (for MySQL it is the database "
                                    "name). If it is right, whoever runs the database grants this login access.",
})


def connection_failure(code) -> str | None:
    """The plain sentence of a connection stage's code, or None for any other code."""
    return CONNECTION_FAILURES.get(code) if isinstance(code, str) else None


_QUOTES = {"'": "'", '"': '"', '`': '`'}


def sql_shape_problem(sql: str) -> str | None:
    """Why `sql` cannot safely be wrapped as a subquery, or None. A refuse-list, not a parser.

    The tenant predicate and the row cap are appended AFTER the declared SQL (`SELECT * FROM (<sql>) AS rows WHERE <tenant> = ...
    LIMIT ...`), so the declared text must not be able to close that parenthesis early or comment out what follows. It is therefore
    one expression whose quotes and parentheses balance, with no comment marker, no escape and no second statement in it."""
    if not isinstance(sql, str):
        return 'the query is not text'
    for marker in ('--', '/*', '*/', '#', '\\', '\x00', '$', ';'):
        if marker in sql:
            return 'the query may not contain ' + ('a NUL character' if marker == '\x00' else repr(marker))
    depth, quote = 0, None
    for char in sql:
        if quote is not None:
            if char == quote:      # a doubled quote closes and reopens, which leaves the state the same
                quote = None
            continue
        if char in _QUOTES:
            quote = char
        elif char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
            if depth < 0:
                return 'the query closes a parenthesis it never opened'
    if quote is not None:
        return 'the query has an unclosed quote'
    if depth != 0:
        return 'the query has an unclosed parenthesis'
    return None


@dataclass(frozen=True)
class NamedQuery:
    """A review-approved declaration, never constructed from model input.

    The outer predicate uses a projected tenant column and a principal-derived bind;
    model parameters cannot replace it. SQL review remains essential for joins,
    functions and projections; a SELECT prefix is not SQL authorization.

    `visitor` names the one declared parameter the host fills from the signed
    widget identity (`widget-user:<id>`); the model never supplies it (its tool has no
    such argument) and the approved declaration, version and source include it.

    `public` says its rows are information anyone may have (stock, prices, free slots), so a website
    visitor may run it; never one person's records, so never together with `visitor`. An approval input too.

    `lookup` ({'param', 'field'}) makes it a lookup by the one identifier its owner has (an order number): the caller gives
    `param`, and a row is returned only when exactly one came back and its column `field` is that value (`lookup_row`). One of
    `visitor`, `public` and `lookup` at most. An approval input too.
    """
    name: str
    sql: str
    parameters: Mapping[str, type]
    tenant_scoped: bool
    tenant_column: str | None
    row_cap: int
    timeout_ms: int
    visitor: str | None = None
    # Parameters the caller may leave out (or send as null); each is used only as `(%(p)s IS NULL OR <expr> = %(p)s)`
    optional: frozenset = frozenset()
    public: bool = False
    lookup: Mapping[str, str] | None = None

    def __post_init__(self):
        # Every refusal here names its own reason in one line, so the designer can act on it.
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise ValueError("the query name is letters, digits and underscores, starting with a letter or underscore")
        if self.tenant_scoped and not self.tenant_column:
            raise ValueError("tenant-scoped queries require a tenant column")
        if self.tenant_column is not None and (not isinstance(self.tenant_column, str) or not _NAME.fullmatch(self.tenant_column)):
            raise ValueError("the tenant column is a plain column name: letters, digits and underscores")
        if type(self.tenant_scoped) is not bool:
            raise ValueError("tenant_scoped must be explicit")
        if not self.tenant_scoped and self.tenant_column is not None:
            raise ValueError("a tenant column requires tenant scope")
        if not isinstance(self.sql, str) or not re.match(r"\s*(SELECT|WITH)\b", self.sql, re.I):
            raise ValueError("the query must start with SELECT or WITH")
        problem = sql_shape_problem(self.sql)   # names the marker, quote or parenthesis it found, including a second statement (';')
        if problem is not None:
            raise ValueError(problem)
        for label, limit in (("row_cap", self.row_cap), ("timeout_ms", self.timeout_ms)):
            if type(limit) is not int or limit < 1:
                raise ValueError(f"{label} must be a whole number of at least 1")
        for name, kind in self.parameters.items():
            if not isinstance(name, str) or not _NAME.fullmatch(name) or name.startswith("__"):
                raise ValueError(f"parameter {name!r} is not a plain name: letters, digits and underscores")
            if kind not in (str, int, float, bool):
                raise ValueError(f"parameter {name!r} must have the type str, int, float or bool")
        if "%" in _BIND.sub("", self.sql):
            raise ValueError("a % in the SQL must be a named bind such as %(name)s")
        binds = set(_BIND.findall(self.sql))
        missing = sorted(binds - set(self.parameters))
        if missing:
            raise ValueError(f"%({missing[0]})s is in the SQL but not declared in parameters")
        unused = sorted(set(self.parameters) - binds)
        if unused:
            raise ValueError(f"parameter {unused[0]!r} is declared but the SQL does not use %({unused[0]})s")
        if self.visitor is not None and (not isinstance(self.visitor, str) or self.visitor not in self.parameters
                                         or self.parameters[self.visitor] not in (str, int)):
            raise ValueError("the signed visitor binds one declared str or int parameter: "
                             f"{self.visitor!r} is not one")
        if type(self.public) is not bool:
            raise ValueError("public is true or false")
        if self.public and self.visitor is not None:
            raise ValueError("a query is public or answers one person's own records (the signed visitor's), never both")
        if not isinstance(self.optional, (frozenset, set, tuple, list)) or not all(isinstance(n, str) for n in self.optional):
            raise ValueError("optional is a set of declared parameter names")
        optional = frozenset(self.optional)
        for name in sorted(optional - set(self.parameters)):
            raise ValueError(f"optional parameter {name!r} is not a declared parameter")
        if self.visitor is not None and self.visitor in optional:
            raise ValueError("the signed visitor binding is never optional")
        problem = optional_form_problem(self.sql, optional)
        if problem is not None:
            raise ValueError(problem)
        if self.lookup is not None:
            self._check_lookup(optional)
        object.__setattr__(self, "optional", optional)
        object.__setattr__(self, "parameters", MappingProxyType(dict(self.parameters)))

    def _check_lookup(self, optional):
        lookup = self.lookup
        if self.public or self.visitor is not None:
            raise ValueError("a query is one of the three: public, the signed visitor's own records, or a lookup")
        if (not isinstance(lookup, Mapping) or set(lookup) != {"param", "field"} or not all(isinstance(v, str) for v in lookup.values())
                or self.parameters.get(lookup["param"]) not in (str, int) or lookup["param"] in optional
                or not _NAME.fullmatch(lookup["field"])):
            raise ValueError("a lookup names one required str or int parameter the visitor gives (param) and the one result column "
                             "that must equal it (field)")
        problem = lookup_form_problem(self.sql, lookup["param"], lookup["field"])
        if problem is not None:
            raise ValueError(problem)
        object.__setattr__(self, "lookup", MappingProxyType(dict(lookup)))

    def bind(self, arguments: Mapping[str, object], tenant_id: str):
        # Every required parameter is given; an optional one may be left out or null (it binds as NULL)
        if not set(self.parameters) - self.optional <= set(arguments) <= set(self.parameters):
            raise ValueError("parameters must match the declaration")
        for name, kind in self.parameters.items():
            value = arguments.get(name)
            if name in self.optional and value is None:
                continue
            if type(value) is not kind or (kind is float and not math.isfinite(value)):
                raise ValueError("parameter has the wrong declared type")
        values = {**{name: None for name in self.optional}, **arguments}
        predicate = ""
        if self.tenant_scoped:
            predicate = f' WHERE "{self.tenant_column}" = %(__tenant_id)s'
            values["__tenant_id"] = tenant_id
        values["__row_cap"] = self.row_cap + 1
        # Ported from hermes-agent@0a374d167 optional-skills/mcp/fastmcp/templates/
        # database_server.py:query(L64-74), with changes: named bound LIMIT and
        # mandatory outer principal predicate; read-only privileges/transaction guard.
        return f"SELECT * FROM ({self.sql}) AS __agentogami_rows{predicate} LIMIT %(__row_cap)s", values


def _bound_tree(sql):
    """`sql` as sqlglot reads it, its binds as :p, or None when neither dialect can. Never run."""
    from sqlglot import ErrorLevel, parse_one
    text = _BIND.sub(lambda found: ':' + found.group(1), sql)
    for dialect in ("postgres", "mysql"):
        try:
            return parse_one(text, read=dialect, error_level=ErrorLevel.RAISE)
        except Exception:   # noqa: BLE001 - try the other dialect; unreadable SQL is the caller's to refuse
            continue
    return None


def result_columns(sql) -> tuple[str, ...]:
    """The names of the columns `sql` returns as its SELECT list spells them, or () when it returns * or cannot be read."""
    from sqlglot import exp
    tree = _bound_tree(sql)
    names = tuple(tree.named_selects) if isinstance(tree, exp.Query) else ()
    return () if any(name in ("", "*") for name in names) else names


def lookup_form_problem(sql, param, field):
    """Why `sql` cannot be a lookup by `param`, or None. The value may only be compared with `=` in a condition: returned as a
    column it would match every record by itself. Nothing on the way to the rows may cut them with LIMIT: a second record of the same
    value would be hidden. A LIMIT inside a value of its own (the last shipment's status) is no such cut."""
    from sqlglot import exp
    tree = _bound_tree(sql)
    if not isinstance(tree, exp.Query):
        return "a lookup must be readable SQL, so its parameter and column can be checked"
    for use in tree.find_all(exp.Placeholder):
        if use.name != param:
            continue
        side = use
        while isinstance(side.parent, (exp.Paren, exp.Cast, exp.Func)) and not isinstance(side.parent, exp.Connector):
            side = side.parent
        if not isinstance(side.parent, exp.EQ) or not isinstance(
                side.find_ancestor(exp.Where, exp.Join, exp.Having, exp.Select), (exp.Where, exp.Join, exp.Having)):
            return (f"a lookup uses %({param})s only as <column> = %({param})s in a condition (lower() or trim() around both sides is "
                    "fine): no LIKE, no range, and never as a returned column")
    for cut in tree.find_all(exp.Limit, exp.Fetch):
        node = cut
        while node.parent is not None and not (node.arg_key == "expressions" and isinstance(node.parent, exp.Select)
                                               or isinstance(node.parent, (exp.Where, exp.Having, exp.Lateral))):
            node = node.parent
        if node.parent is None:
            return "a lookup has no LIMIT: two records with the same value must be seen as two, and then none is shown"
    names = result_columns(sql)
    if names and field.casefold() not in {name.casefold() for name in names}:
        return f"the lookup's field {field!r} is not a column the query returns ({', '.join(names)}): add it to the SELECT list"
    return None


def lookup_row(query, arguments, result):
    """`result` of a lookup by one identifier, or `not_found` unless it is the one record whose own `field` is the value given: the
    same check, and the same silence about what else exists, as a connector's lookup has."""
    if query.lookup is None or not result.ok:
        return result
    from agentogami.connector_recipes import same_value
    field = query.lookup["field"].casefold()
    values = [value for row in result.rows for name, value in row.items() if name.casefold() == field]
    given = arguments.get(query.lookup["param"])
    if result.capped or len(result.rows) != 1 or len(values) != 1 or not same_value(values[0], given):
        return SqlResult(False, "not_found")
    return result


def optional_form_problem(sql, optional):
    """Why the optional parameters of `sql` are not each used only in the standard form, or None. Every use of an
    optional %(p)s must be the guard `%(p)s IS NULL` or sit in the other side of that guard's OR, and the other side must use
    it: leaving it out then drops exactly that filter. The SQL is read with sqlglot (binds as :p), never run."""
    if not optional:
        return None
    from sqlglot import exp
    tree = _bound_tree(sql)
    if tree is None:
        return "the query must be readable SQL to check its optional parameters"

    def bare(node):
        while isinstance(node, exp.Paren):
            node = node.this
        return node
    for name in sorted(optional):
        uses = [node for node in tree.find_all(exp.Placeholder) if node.name == name]
        covered, filters = set(), 0
        for guard in tree.find_all(exp.Or):
            sides = [bare(guard.this), bare(guard.expression)]
            for index, side in enumerate(sides):
                if (isinstance(side, exp.Is) and isinstance(side.expression, exp.Null)
                        and isinstance(side.this, exp.Placeholder) and side.this.name == name):
                    inside = [node for node in sides[1 - index].find_all(exp.Placeholder) if node.name == name]
                    if inside:
                        covered.add(id(side.this))
                        covered.update(id(node) for node in inside)
                        filters += len(inside)
        if not filters or any(id(node) not in covered for node in uses):
            return (f"optional parameter {name!r} must appear only as (%({name})s IS NULL OR <column> = %({name})s): "
                    "left out, it then drops exactly that filter")
    return None


@dataclass(frozen=True)
class SqlDestination:
    host: str
    port: int
    database: str
    schema: str
    driver: str = "postgresql"

    def __post_init__(self):
        if not isinstance(self.host, str) or not self.host or any(c in self.host for c in "/\\@, %\r\n\t"):
            raise ValueError("destination must be one bare host")
        try:
            ipaddress.ip_address(self.host)
        except ValueError:
            if len(self.host) > 253 or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", self.host):
                raise ValueError("destination host is invalid") from None
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("destination port is invalid")
        if not all(isinstance(n, str) and _NAME.fullmatch(n) for n in (self.database, self.schema)):
            raise ValueError("database and schema must be fixed identifiers")
        if self.driver not in ("postgresql", "mysql"):
            raise ValueError("unsupported database driver")


@dataclass(frozen=True)
class SqlSshRoute:
    """Trusted, immutable companion ref and exact numeric DB route."""
    credential: SecretRef
    credential_version: str
    bastion_host: str
    bastion_port: int
    host_key: str
    target_ip: str

    def __post_init__(self):
        if (not isinstance(self.credential, SecretRef) or type(self.credential_version) is not str
                or not re.fullmatch(r"0|[1-9][0-9]*", self.credential_version)):
            raise ValueError("SSH needs an exact credential revision")
        # Reuse the strict bare-host/port contract, including IPv6 literals.
        SqlDestination(self.bastion_host, self.bastion_port, "fixed", "fixed")
        try:
            ip = ipaddress.ip_address(self.target_ip)
            if ip.is_unspecified or ip.is_multicast or ip.is_link_local or ip.is_reserved or "%" in self.target_ip:
                raise ValueError
            kind, encoded = self.host_key.split(" ")
            wire = base64.b64decode(encoded, validate=True)
            size = struct.unpack(">I", wire[:4])[0]
            if wire[4:4 + size] != kind.encode("ascii") or kind != "ssh-ed25519":
                raise ValueError
            if struct.unpack(">I", wire[4 + size:8 + size])[0] != 32 or len(wire) != size + 40:
                raise ValueError
        except (ValueError, TypeError, AttributeError, struct.error):
            raise ValueError("SSH needs a numeric target and one pinned ed25519 host key") from None

    @classmethod
    def from_metadata(cls, value):
        try:
            return cls(**{**value, "credential": SecretRef(secret=value["credential"])})
        except (TypeError, KeyError, ValueError):
            raise ValueError("invalid fixed SSH route metadata") from None


@dataclass(frozen=True)
class SqlBinding:
    client_id: str
    tenant_id: str
    subject_id: str
    credential: SecretRef
    credential_version: str
    destination: SqlDestination
    ssh: SqlSshRoute | None = None

    def __post_init__(self):
        if not all(isinstance(n, str) and n.strip() for n in (self.client_id, self.tenant_id, self.subject_id, self.credential_version)):
            raise ValueError("credential binding needs exact client, tenant, subject and version")
        if not isinstance(self.credential, SecretRef) or not isinstance(self.destination, SqlDestination):
            raise ValueError("credential binding requires a secret ref and fixed destination")
        if self.ssh is not None and (not isinstance(self.ssh, SqlSshRoute) or self.ssh.credential == self.credential):
            raise ValueError("SSH requires a distinct immutable companion credential")

    @classmethod
    def from_metadata(cls, client_id, tenant_id, subject_id, credential, version, metadata):
        fields = dict(metadata)
        ssh = fields.pop("ssh", None)
        return cls(client_id, tenant_id, subject_id, credential, str(version), SqlDestination(**fields),
                   None if ssh is None else SqlSshRoute.from_metadata(ssh))


@dataclass(frozen=True)
class SqlResult:
    ok: bool
    error: str | None = None
    rows: tuple = ()
    columns: tuple = ()
    capped: bool = False
    untrusted: bool = True
    # review 1 (1): with `sql_statement_failed` only, the server's five-character SQLSTATE (a fixed code, never its message,
    # which can quote data), so the agent can correct its own SQL
    sqlstate: str | None = None

    def __post_init__(self):
        if self.error is not None and (type(self.error) is not str or self.error not in _ERROR_CODES):
            object.__setattr__(self, "error", "database_unavailable")
        if self.sqlstate is not None and (self.error != "sql_statement_failed" or type(self.sqlstate) is not str
                                          or not _SQLSTATE.fullmatch(self.sqlstate)):
            object.__setattr__(self, "sqlstate", None)


@dataclass(frozen=True)
class ProbeResult(SqlResult):
    """A passed probe: `tables` is how many tables the login reads in the schema (None: the driver did not count)."""
    tables: int | None = None


async def _external(callback, *args):
    # Authority/resolver failures are opaque, even if they use our exception
    # class with a valid driver code. Only the trusted driver classifies SQL.
    try:
        return await callback(*args)
    except Exception:
        raise SqlRefused("database_unavailable") from None


class SqlHelper:
    """Host-owned service; only sanitized SqlResult values cross the RPC bridge.

    authorize_metadata checks credential-card host authority for fixed probes.
    authorize_rows checks the authenticated staff's approved task or named-tool
    scope, including exact binding/ref/version/destination. Neither callback is
    model input. Approval issuance, audit and nested-operation recovery stay in
    dispatch and the trusted tool bridge (04.58); this adapter grants nothing.
    """
    def __init__(self, *, binding, secrets, driver, authorize_metadata, authorize_rows, queries=(), _spawn_io=None,
                 _credential_owner=None, _completed=None):
        self.binding = binding
        self.secrets = secrets
        self.driver = driver
        self.authorize_metadata = authorize_metadata
        self.authorize_rows = authorize_rows
        self._spawn_io = _spawn_io
        # A trusted fixed-tool host may retain a separate credential owner;
        # authorize_rows still judges the requester, whose tenant binds SQL.
        # Omitting this private seam preserves the original owner-only helper.
        self._credential_owner = _credential_owner
        self._completed = _completed
        from .free import FreeSqlAccess
        registry = {}
        for query in queries:
            if not isinstance(query, (NamedQuery, FreeSqlAccess)):   # An approved free-SQL access is a declaration too
                raise ValueError("queries must be reviewed NamedQuery declarations")
            if query.name in registry:
                raise ValueError("duplicate named query declaration")
            registry[query.name] = query
        self._queries = MappingProxyType(registry)

    @asynccontextmanager
    async def _credential(self):
        # Private sealed custody scopes keep authority locks through BOTH helper
        # network paths. Other existing SecretResolver adapters are unchanged.
        if self.binding.ssh is not None:
            scoped = getattr(self.secrets, "_resolve_sql_scoped", None)
            if scoped is None:
                raise SqlRefused("credential_invalid")
            async with scoped(self.binding) as credentials:
                yield credentials
            return
        scoped = getattr(self.secrets, "_resolve_scoped", None)
        if scoped is None:
            yield await _external(self.secrets.resolve, self.binding.credential), None
        else:
            async with scoped(self.binding.credential, _binding=self.binding) as credential:
                yield credential, None

    async def _deadline(self, operation, timeout_ms):
        # The one outer budget includes authority/key/lock waits, setup, DB I/O
        # and teardown. Cancellation joins the entire owned invocation before
        # its custody scope can end; a second cancel cannot abandon cleanup.
        deadline = time.monotonic() + timeout_ms / 1000
        previous = _SQL_DEADLINE.get()
        if previous is not None:
            deadline = min(deadline, previous)
        token = _SQL_DEADLINE.set(deadline)
        try:
            spawn_io = getattr(self, '_spawn_io', None)
            task = asyncio.create_task(operation()) if spawn_io is None else spawn_io(operation)
        finally:
            _SQL_DEADLINE.reset(token)
        try:
            done, _ = await asyncio.wait({task}, timeout=max(0, deadline - time.monotonic()))
            if not done:
                return SqlResult(False, "query_cancelled")
            return task.result()
        finally:
            async def stop():
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            cleanup = asyncio.create_task(stop())
            cancelled = False
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    cancelled = True
            cleanup.result()
            if cancelled:
                raise asyncio.CancelledError

    async def read(self, principal, name, parameters):
        if self.binding.ssh is None:
            return await self._read(principal, name, parameters)
        from .postgres import _PROBE_TIMEOUT_MS
        query = self._queries.get(name)
        return await self._deadline(lambda: self._read(principal, name, parameters),
                                    _PROBE_TIMEOUT_MS if query is None else query.timeout_ms)

    async def _read(self, principal, name, parameters):
        owner = principal if self._credential_owner is None else self._credential_owner
        if (not isinstance(principal, Principal) or not isinstance(owner, Principal)
                or (principal.client_id, principal.tenant_id) != (self.binding.client_id, self.binding.tenant_id)
                or (owner.client_id, owner.tenant_id, owner.subject_id) != (
                    self.binding.client_id, self.binding.tenant_id, self.binding.subject_id)):
            return SqlResult(False, "scope_refused")
        try:
            if await _external(self.authorize_rows, principal, self.binding, name) is not True:
                return SqlResult(False, "rows_not_approved")
            query = self._queries.get(name)
            if query is None:
                return SqlResult(False, "query_not_declared")
            try:
                # A free-SQL access's bind is its checker (adapters/sql/free.py), before the secret is resolved
                statement, bound = query.bind(parameters, principal.tenant_id)
            except SqlRefused as error:       # The checker's own named reason
                return SqlResult(False, error.code)
            except (ValueError, TypeError):
                return SqlResult(False, "parameters_refused")
            async with self._credential() as (credential, ssh):
                kwargs = {} if ssh is None else {"_ssh": (self.binding.ssh, ssh)}
                result = await self.driver.read(self.binding.destination, credential, query, statement, bound, **kwargs)
                return await self._finished(result,query,credential,ssh)
        except SqlRefused as error:
            return SqlResult(False, error.code, sqlstate=error.sqlstate)
        except Exception:
            return SqlResult(False, "database_unavailable")

    async def explore(self, principal, sql, parameters):
        """Unreviewed SQL under explicit host row authority, with one total deadline."""
        return await self._deadline(lambda: self._explore(principal, sql, parameters), 30_000)

    async def _explore(self, principal, sql, parameters):
        from .exploration import ExplorationQuery
        if not isinstance(principal, Principal) or (principal.client_id, principal.tenant_id, principal.subject_id) != (
                self.binding.client_id, self.binding.tenant_id, self.binding.subject_id):
            return SqlResult(False, "scope_refused")
        try:
            if await _external(self.authorize_rows, principal, self.binding, 'sql_explore') is not True:
                return SqlResult(False, "rows_not_approved")
            try:
                query = ExplorationQuery(sql, parameters)
                statement, bound = query.bind()
            except (ValueError, TypeError):
                return SqlResult(False, "parameters_refused")
            async with self._credential() as (credential, ssh):
                kwargs = {} if ssh is None else {"_ssh": (self.binding.ssh, ssh)}
                result = await self.driver.read(self.binding.destination, credential, query, statement, bound, **kwargs)
                return await self._finished(result,query,credential,ssh)
        except SqlRefused as error:
            return SqlResult(False, error.code)
        except Exception:
            return SqlResult(False, "database_unavailable")

    async def _finished(self,result,query,credential,ssh):
        result = safe_result(result,credential,ssh)
        if result.ok and self._completed is not None:
            # Fixed trusted-host completion, inside the existing credential
            # scope. Secrets remain here; metadata must pass the exact same
            # credential/node/serialization checks before any host persistence.
            def safe_metadata(value,*,_sha256=()):
                return safe_result(SqlResult(True,rows=(value,)),credential,ssh,_sha256=_sha256).rows[0]
            await self._completed(result,query,safe_metadata)
        return result

    async def probe(self, principal):
        if self.binding.ssh is None:
            return await self._probe(principal)
        from .postgres import _PROBE_TIMEOUT_MS
        return await self._deadline(lambda: self._probe(principal), _PROBE_TIMEOUT_MS)

    async def _probe(self, principal):
        if not isinstance(principal, Principal) or (principal.client_id, principal.tenant_id, principal.subject_id) != (
                self.binding.client_id, self.binding.tenant_id, self.binding.subject_id):
            return SqlResult(False, "scope_refused")
        try:
            if await _external(self.authorize_metadata, principal, self.binding, "probe") is not True:
                return SqlResult(False, "metadata_not_approved")
            async with self._credential() as (credential, ssh):
                kwargs = {} if ssh is None else {"_ssh": (self.binding.ssh, ssh)}
                tables = await self.driver.probe(self.binding.destination, credential, **kwargs)
            return ProbeResult(True, tables=tables if type(tables) is int else None)
        except SqlRefused as error:
            return SqlResult(False, error.code)
        except Exception:
            return SqlResult(False, "database_unavailable")


class SqlRefused(ValueError):
    """Only a fixed diagnostic code crosses the adapter boundary (and, with `sql_statement_failed`, a SQLSTATE: )."""
    def __init__(self, code, sqlstate=None, column=None, hint=None):
        self.code = code
        # With `sql_value_not_bound` or `sql_not_schema_qualified` only, the free-SQL checker's one-sentence correction of
        # the caller's own statement; like `column`, it stays in this process (the tool's return carries it, never SqlResult)
        self.hint = hint if code in ("sql_value_not_bound", "sql_not_schema_qualified") and isinstance(hint, str) else None
        self.sqlstate = sqlstate if code == "sql_statement_failed" and isinstance(sqlstate, str) and _SQLSTATE.fullmatch(
            sqlstate) else None
        # With `sql_column_not_approved` only, the approved table and the column the SQL named (`schema.table.column`, plain
        # lower-case names), so the brain can name it; it stays in this process (the tool's return carries it, never SqlResult)
        self.column = column if code == "sql_column_not_approved" and isinstance(column, str) and COLUMN_NAME.fullmatch(column) else None
        super().__init__(code)


COLUMN_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}\.[a-z_][a-z0-9_]{0,62}\.[a-z_][a-z0-9_]{0,62}")


from .postgres import PostgresDriver  # noqa: E402 - declarations precede driver implementation
from .mysql import MySQLDriver  # noqa: E402 - optional dependency imported only on use
from .results import safe_result  # noqa: E402
from .free import REFUSALS as _FREE_REFUSALS  # noqa: E402

# The free-SQL checker's named reasons, and the run-time host's, cross the adapter boundary as fixed codes too
_ERROR_CODES = _ERROR_CODES | frozenset(_FREE_REFUSALS) | frozenset((
    "free_sql_postgres_only", "free_sql_not_dedicated", "free_sql_visitor_refused", "free_sql_not_in_test_world",
    "free_sql_not_approved", "team_query_visitor_refused"))
