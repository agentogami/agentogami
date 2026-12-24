"""04.88a / amended fixed, trusted metadata, never sample rows (except the profile of the columns a caller
lists, `profile.py`, whose values appear only when the caller says the client's mark allows them).

The layout of a schema is a fixed number of catalog reads, each for the whole schema, in one session: it does not grow with
the number of tables. A table's `row_count` is exact when a count bounded at EXACT_COUNT_ROWS finished, else the catalog
statistics' estimate (`row_count_estimated`), else None: unknown, never 0. Exact counts describe the exact
credential/schema/role/RLS visibility; a table with row security is never given the estimate, which counts every row. This
service does not promise application tenant filtering inside a shared customer table.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import time

from agentogami.contracts import Principal
from . import NamedQuery, SqlHelper, SqlRefused, SqlResult, _SQL_DEADLINE, _external, safe_result
from .results import _NODES

_TIMEOUT_MS = 30_000
# PROPOSED: a table the statistics put at this many rows or fewer, or do not know, is counted exactly; a count reads at most
# one row more, so a large table never turns into a full scan.
EXACT_COUNT_ROWS = 10_000
# PROPOSED: one count statement's time, and all counting's; a count that is cut leaves the estimate or unknown.
COUNT_MS = 2_000
COUNTS_MS = 6_000
_COUNT_MARGIN_S = 1.0   # the service's own final checks and teardown keep this much of its total deadline
_CHECKED_ROWS = 500     # catalog rows checked together, under `safe_result`'s own bound; the whole is checked again at the end
_PG_TABLES = """SELECT c.relname AS name, c.reltuples::pg_catalog.int8 AS estimate, c.relrowsecurity AS secured
 FROM pg_catalog.pg_class c
 JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname=%(schema)s AND c.relkind IN ('r','p')
 AND (pg_catalog.has_table_privilege(current_user,c.oid,'SELECT')
 OR pg_catalog.has_any_column_privilege(current_user,c.oid,'SELECT')) ORDER BY c.relname"""
_PG_COLUMNS = """SELECT table_name::pg_catalog.text AS table_name, column_name AS name, data_type AS type,
 is_nullable AS nullable FROM information_schema.columns WHERE table_schema=%(schema)s AND EXISTS (
 SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname=%(schema)s AND c.relname=columns.table_name::pg_catalog.text AND c.relkind IN ('r','p'))
 ORDER BY table_name, ordinal_position"""
_PG_PK = """SELECT c.relname AS table_name, a.attname AS name FROM pg_catalog.pg_index i
 JOIN pg_catalog.pg_class c ON c.oid=i.indrelid
 JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, position)
 JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.attnum
 WHERE n.nspname=%(schema)s AND c.relkind IN ('r','p') AND i.indisprimary
 AND NOT EXISTS (SELECT 1 FROM unnest(i.indkey) WITH ORDINALITY AS visible(attnum,position)
 WHERE visible.position<=i.indnkeyatts
 AND NOT pg_catalog.has_column_privilege(current_user,c.oid,visible.attnum,'SELECT'))
 AND k.position<=i.indnkeyatts ORDER BY c.relname, k.position"""
_PG_FK = """SELECT c.relname AS table_name, a.attname AS column, rn.nspname AS ref_schema,
 rc.relname AS ref_table, ra.attname AS ref_column
 FROM pg_catalog.pg_constraint f JOIN pg_catalog.pg_class c ON c.oid=f.conrelid
 JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 JOIN pg_catalog.pg_class rc ON rc.oid=f.confrelid
 JOIN pg_catalog.pg_namespace rn ON rn.oid=rc.relnamespace
 CROSS JOIN LATERAL unnest(f.conkey,f.confkey) WITH ORDINALITY AS k(src,dst,position)
 JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.src
 JOIN pg_catalog.pg_attribute ra ON ra.attrelid=rc.oid AND ra.attnum=k.dst
 WHERE n.nspname=%(schema)s AND c.relkind IN ('r','p') AND f.contype='f'
 AND pg_catalog.has_schema_privilege(current_user,rn.oid,'USAGE')
 AND NOT EXISTS (SELECT 1 FROM unnest(f.conkey,f.confkey) AS visible(src,dst)
 WHERE NOT pg_catalog.has_column_privilege(current_user,c.oid,visible.src,'SELECT')
 OR NOT pg_catalog.has_column_privilege(current_user,rc.oid,visible.dst,'SELECT'))
 ORDER BY c.relname,f.conname,k.position"""
_MY_TABLES = """SELECT TABLE_NAME AS name, TABLE_ROWS AS estimate, 0 AS secured FROM information_schema.TABLES
 WHERE TABLE_SCHEMA=%(schema)s AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME"""
_MY_COLUMNS = """SELECT TABLE_NAME AS table_name, COLUMN_NAME AS name, DATA_TYPE AS type, IS_NULLABLE AS nullable
 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%(schema)s
 ORDER BY TABLE_NAME, ORDINAL_POSITION"""
_MY_PK = """SELECT TABLE_NAME AS table_name, COLUMN_NAME AS name FROM information_schema.KEY_COLUMN_USAGE
 WHERE TABLE_SCHEMA=%(schema)s AND CONSTRAINT_NAME='PRIMARY'
 ORDER BY TABLE_NAME, ORDINAL_POSITION"""
_MY_FK = """SELECT k.TABLE_NAME AS table_name, k.COLUMN_NAME AS `column`, k.REFERENCED_TABLE_SCHEMA AS ref_schema,
 k.REFERENCED_TABLE_NAME AS ref_table, k.REFERENCED_COLUMN_NAME AS ref_column
 FROM information_schema.KEY_COLUMN_USAGE k WHERE k.TABLE_SCHEMA=%(schema)s
 AND k.REFERENCED_TABLE_NAME IS NOT NULL
 AND NOT EXISTS (SELECT 1 FROM information_schema.KEY_COLUMN_USAGE needed
 LEFT JOIN information_schema.COLUMNS source ON BINARY source.TABLE_SCHEMA=BINARY needed.TABLE_SCHEMA
 AND BINARY source.TABLE_NAME=BINARY needed.TABLE_NAME AND source.COLUMN_NAME=needed.COLUMN_NAME
 LEFT JOIN information_schema.COLUMNS target ON BINARY target.TABLE_SCHEMA=BINARY needed.REFERENCED_TABLE_SCHEMA
 AND BINARY target.TABLE_NAME=BINARY needed.REFERENCED_TABLE_NAME AND target.COLUMN_NAME=needed.REFERENCED_COLUMN_NAME
 WHERE BINARY needed.CONSTRAINT_SCHEMA=BINARY k.CONSTRAINT_SCHEMA
 AND BINARY needed.TABLE_SCHEMA=BINARY k.TABLE_SCHEMA AND BINARY needed.TABLE_NAME=BINARY k.TABLE_NAME
 AND needed.CONSTRAINT_NAME=k.CONSTRAINT_NAME
 AND (source.COLUMN_NAME IS NULL OR target.COLUMN_NAME IS NULL))
 ORDER BY k.TABLE_NAME,k.CONSTRAINT_NAME,k.ORDINAL_POSITION"""

# review 2 (3): the pg_catalog functions callable on a whole row by attribute notation (`alias.name`), read from the
# client's own catalog when a free-SQL access is proposed (adapters/sql/free.py RECORD_FUNCTIONS is the floor).
_PG_RECORD_FUNCTIONS = """SELECT DISTINCT p.proname AS name FROM pg_catalog.pg_proc p
 JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
 WHERE n.nspname='pg_catalog' AND p.pronargs>=1 AND p.pronargs-p.pronargdefaults<=1
 AND p.proargtypes[0] IN ('pg_catalog.record'::pg_catalog.regtype,'pg_catalog.anyelement'::pg_catalog.regtype,
 'pg_catalog."any"'::pg_catalog.regtype,'pg_catalog.anycompatible'::pg_catalog.regtype,
 'pg_catalog.anynonarray'::pg_catalog.regtype,'pg_catalog.anycompatiblenonarray'::pg_catalog.regtype)
 ORDER BY 1"""


@dataclass(frozen=True)
class IntrospectionResult:
    ok: bool
    error: str | None = None
    metadata: dict | None = None
    untrusted: bool = True
    profile: dict | None = None   # The listed columns' profile (profile.py), when one was asked for

    @property
    def message(self) -> str | None:
        """The plain sentence of a failed connection stage (`connection_failure`), else None."""
        from . import connection_failure
        return connection_failure(self.error)


def _requested(requested) -> bool:
    """Whether `requested` is a profile request: a non-empty mapping of names to sequences of names."""
    from collections.abc import Mapping
    return (isinstance(requested, Mapping) and bool(requested) and all(
        isinstance(key, str) and isinstance(columns, (list, tuple)) and all(isinstance(c, str) for c in columns)
        for key, columns in requested.items()))


async def _no_rows(*args):
    return False


def _quote(value: str) -> str:
    # Catalog names are still hostile input. SQL standard doubled delimiters (MySQL ANSI_QUOTES is set by the native driver)
    return '"' + value.replace('"', '""') + '"'


def _statement(limit_ms) -> NamedQuery:
    # Typed limit carrier only: the statements are private fixed templates or COUNT on catalog-derived quoted identifiers.
    return NamedQuery("fixed_metadata", "SELECT 1", {}, False, None, _NODES, limit_ms)


def _count_statement(schema, names) -> str:
    """One statement counting each of `names` as far as EXACT_COUNT_ROWS + 1 rows, so its work is bounded."""
    return " UNION ALL ".join(
        f"SELECT {index} AS i, COUNT(*) AS n FROM (SELECT 1 FROM {_quote(schema)}.{_quote(name)} "
        f"LIMIT {EXACT_COUNT_ROWS + 1}) AS t{index}" for index, name in enumerate(names))


def _counts(schema, found, deadline):
    """The plan's counting: {name: rows, as far as EXACT_COUNT_ROWS + 1} of the tables `found` (name, estimate, secured)
    that are small or of unknown size, and of those with row security. Tables with a policy of their own are counted apart,
    so a slow one does not take the others with it; a batch that fails is counted again one table at a time, inside the same
    time."""
    until = min(time.monotonic() + COUNTS_MS / 1000, deadline - _COUNT_MARGIN_S)
    plain = [name for name, estimate, secured in found if not secured and (estimate is None or estimate <= EXACT_COUNT_ROWS)]
    pending = [group for group in (plain, [name for name, _, secured in found if secured]) if group]
    counted = {}
    while pending:
        batch = pending.pop(0)
        left = int((until - time.monotonic()) * 1000)
        if left < 1:
            break
        result = yield _statement(min(COUNT_MS, left)), _count_statement(schema, batch), None, True
        if not result.ok:
            if len(batch) > 1:
                pending.extend([name] for name in batch)
            continue
        for row in result.rows:
            if type(row["i"]) is not int or type(row["n"]) is not int or row["n"] < 0:
                raise SqlRefused("result_type_refused")
            counted[batch[row["i"]]] = row["n"]
    return counted


def _row_count(counted, estimate, secured) -> dict:
    """`row_count` of one table: the finished exact count, else the statistics' estimate (marked), else None (unknown)."""
    if counted is not None and counted <= EXACT_COUNT_ROWS:
        return {"row_count": counted}
    # An estimate of 0 or -1 says nothing (never analysed, or analysed while empty); a count past the bound disproves a
    # small one. Row security hides rows the estimate counts, so it is never shown for such a table.
    if not secured and estimate is not None and estimate > 0 and (counted is None or estimate > EXACT_COUNT_ROWS):
        return {"row_count": estimate, "row_count_estimated": True}
    return {"row_count": None}


async def _one_by_one(driver, destination, credential, steps, kwargs):
    """A layout plan on a driver that has only `read`: each statement in its own verified session."""
    step = next(steps)
    while True:
        query, statement, bound, recoverable = step
        try:
            result = await driver.read(destination, credential, query, statement, bound, **kwargs)
        except SqlRefused as error:
            if not recoverable:
                raise
            result = SqlResult(False, error.code)
        try:
            step = steps.send(result)
        except StopIteration as done:
            return done.value


class SqlIntrospector(SqlHelper):
    """Host-only entry point. No SQL, query name, limit or task grant is input.

    Reuse the SQL helper's exact scoped (including paired SSH) credential custody
    and supervised deadline. Its inherited row entry point has no row authority.
    """
    def __init__(self, *, binding, secrets, driver, authorize_metadata):
        super().__init__(binding=binding, secrets=secrets, driver=driver,
            authorize_metadata=authorize_metadata, authorize_rows=_no_rows)

    async def introspect(self, principal, *, profile=None, values=False):
        """The schema; with `profile` ({schema.table: [columns]}) also those columns' profile. `values` is the
        caller's reading of the client's mark (the host's), never a model's: without it the profile holds shapes only."""
        result = await self._deadline(lambda: self._introspect(principal, profile, values is True), _TIMEOUT_MS)
        if isinstance(result, SqlResult):  # the shared supervisor's timeout result
            return IntrospectionResult(False, result.error)
        return result

    async def _introspect(self, principal, requested=None, values=False):
        if not isinstance(principal, Principal) or (
                principal.client_id, principal.tenant_id, principal.subject_id) != (
                self.binding.client_id, self.binding.tenant_id, self.binding.subject_id):
            return IntrospectionResult(False, "scope_refused")
        try:
            if await _external(self.authorize_metadata, principal, self.binding, "introspect") is not True:
                return IntrospectionResult(False, "metadata_not_approved")
            destination = self.binding.destination
            postgres = destination.driver == "postgresql"
            if ((postgres and (destination.schema.startswith("pg_") or destination.schema == "information_schema"))
                    or (not postgres and (destination.schema != destination.database
                        or destination.schema.lower() in {"information_schema", "mysql", "performance_schema", "sys"}))):
                return IntrospectionResult(False, "credential_scope_unavailable")
            async with self._credential() as (credential, ssh):
                kwargs = {} if ssh is None else {"_ssh": (self.binding.ssh, ssh)}

                deadline = _SQL_DEADLINE.get()   # read here: a driver's worker thread does not carry it

                def time_left(limit_ms=None):
                    remaining = int((deadline - time.monotonic()) * 1000)
                    if limit_ms is not None:
                        remaining = min(remaining, limit_ms)
                    if remaining < 1:
                        raise SqlRefused("query_cancelled")
                    return remaining

                def checked(result):
                    if not result.ok:
                        raise SqlRefused(result.error or "database_unavailable")
                    if result.capped:
                        raise SqlRefused("result_bounds_exceeded")
                    return [row for start in range(0, len(result.rows), _CHECKED_ROWS) for row in safe_result(
                        SqlResult(True, rows=result.rows[start:start + _CHECKED_ROWS]), credential, ssh).rows]

                def catalog(statement, bound):
                    return checked((yield _statement(time_left()), statement, bound, False))

                async def fetch(statement, bound, limit_ms=None):
                    carrier = _statement(time_left(limit_ms))
                    return checked(await self.driver.read(destination, credential, carrier, statement, bound, **kwargs))

                
                # introspect_database(L309-337), with changes: whole-schema catalog reads -> quote -> bounded counts ->
                # fixed shape. PG/MySQL catalogs replace SQLite PRAGMAs; never copy defaults, comments, definitions or
                # row values.
                def layout():
                    templates = ((_PG_TABLES, _PG_COLUMNS, _PG_PK, _PG_FK) if postgres else
                                 (_MY_TABLES, _MY_COLUMNS, _MY_PK, _MY_FK))
                    schema = {"schema": destination.schema}
                    listed = yield from catalog(templates[0], schema)
                    for item in listed:
                        if type(item["name"]) is not str or not item["name"] or "\x00" in item["name"]:
                            raise SqlRefused("result_type_refused")
                        if item["estimate"] is not None and type(item["estimate"]) is not int:
                            raise SqlRefused("result_type_refused")
                    parts = []
                    for template in templates[1:]:
                        grouped = {}
                        for row in (yield from catalog(template, schema) if listed else iter(())):
                            grouped.setdefault(row["table_name"], []).append(row)
                        parts.append(grouped)
                    functions = None
                    if postgres and getattr(self.driver, "strict_grants", False) is True:
                        # Only a free-SQL proposal's read (its strict driver) lists them; the brain's own read is as before
                        functions = [item["name"] for item in (yield from catalog(_PG_RECORD_FUNCTIONS, None))]
                        if any(type(name) is not str for name in functions):
                            raise SqlRefused("result_type_refused")
                    found = [(item["name"], item["estimate"], bool(item["secured"])) for item in listed]
                    counted = yield from _counts(destination.schema, found, deadline)
                    columns_of, primary_of, foreign_of = parts
                    tables = []
                    for name, estimate, secured in found:
                        columns = columns_of.get(name)
                        if not columns or any(c["nullable"] not in ("YES", "NO") for c in columns):
                            raise SqlRefused("credential_scope_unavailable")
                        # Visibility guards omit an entire composite key, preserving
                        # its identity and order rather than inventing a partial key.
                        tables.append({"name": name, "columns": [{"name": c["name"], "type": c["type"],
                            "nullable": c["nullable"] == "YES"} for c in columns],
                            "primary_keys": [key["name"] for key in primary_of.get(name, ())],
                            "foreign_keys": [{key: fk[key] for key in
                                ("column", "ref_schema", "ref_table", "ref_column")} for fk in foreign_of.get(name, ())],
                            **_row_count(counted.get(name), estimate, secured)})
                    return tables, functions

                read_steps = getattr(self.driver, "read_steps", None)
                if read_steps is None:
                    tables, functions = await _one_by_one(self.driver, destination, credential, layout(), kwargs)
                else:
                    tables, functions = await read_steps(destination, credential, layout(), time_left(), **kwargs)
                metadata = {"engine": destination.driver,
                    "schemas": [{"name": destination.schema, "tables": tables}]}
                if functions is not None:
                    metadata["record_functions"] = functions
                safe = safe_result(SqlResult(True, rows=(metadata,)), credential, ssh)
                found = None
                if _requested(requested):
                    from .profile import profile
                    try:
                        found = await profile(lambda statement, limit: fetch(statement, None, limit), destination.schema,
                            tables, requested, postgres=postgres, values=values, deadline=_SQL_DEADLINE.get())
                        # its own bound and credential check: the schema's budget is not shared with it
                        found = json.loads(json.dumps(safe_result(SqlResult(True, rows=(found,)), credential, ssh).rows[0]))
                    except Exception:   # noqa: BLE001 - the profile never fails the schema read
                        found = {"untrusted": True, "values": False, "error": "not profiled"}
                return IntrospectionResult(True, metadata=json.loads(json.dumps(safe.rows[0])), profile=found)
        except SqlRefused as error:
            return IntrospectionResult(False, SqlResult(False, error.code).error)
        except Exception:
            return IntrospectionResult(False, "database_unavailable")
